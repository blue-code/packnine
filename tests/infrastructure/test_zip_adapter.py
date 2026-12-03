"""zip_adapter.py 에 대한 TDD 테스트 (RED 단계에서 먼저 작성).

표준 zipfile 기반 어댑터의 round-trip, 진행률 콜백, 그리고
보안 정책(ArchiveSecurityPolicy)이 인프라 계층에서도 실제로 작동하는지를 검증한다.
"""
from __future__ import annotations

import os
import pathlib
import zipfile

import pyzipper
import pytest

from packnine.domain.exceptions import (
    CorruptedArchiveError,
    InvalidPasswordError,
    UnsafeArchiveEntryError,
)
from packnine.domain.value_objects import CompressionLevel
from packnine.infrastructure.zip_adapter import ZipArchiveReader, ZipArchiveWriter
from tests.infrastructure.conftest import assert_tree_equal, make_sample_source_tree



def reader_entries(archive_path: pathlib.Path):
    """아카이브 엔트리 목록을 읽어 돌려주는 테스트 도우미."""
    reader = ZipArchiveReader(archive_path)
    try:
        return reader.list_entries()
    finally:
        reader.close()

class TestZipRoundTrip:
    def test_round_trip_without_password(self, tmp_path: pathlib.Path):
        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "out.zip"

        writer = ZipArchiveWriter(archive_path)
        writer.add_files([src])
        writer.close()

        reader = ZipArchiveReader(archive_path)
        entries = reader.list_entries()
        assert len(entries) > 0
        names = {e.name for e in entries}
        assert "source/a.txt" in names
        assert "source/sub/c.txt" in names

        dest = tmp_path / "extracted"
        reader.extract_all(dest)
        reader.close()

        assert_tree_equal(src, dest / "source")

    def test_round_trip_with_store_level(self, tmp_path: pathlib.Path):
        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "store.zip"

        writer = ZipArchiveWriter(archive_path, compression_level=CompressionLevel.STORE)
        writer.add_files([src])
        writer.close()

        reader = ZipArchiveReader(archive_path)
        dest = tmp_path / "extracted_store"
        reader.extract_all(dest)
        reader.close()

        assert_tree_equal(src, dest / "source")

    def test_round_trip_with_password(self, tmp_path: pathlib.Path):
        # pyzipper 기반 AES-256 암호화 zip의 round-trip. 과거에는 표준 zipfile의 한계로
        # password를 받아놓고 조용히 무시했는데(사용자는 암호가 걸렸다고 믿는 최악의 동작),
        # pyzipper 도입으로 진짜 암호화를 적용한다.
        src = make_sample_source_tree(tmp_path, name="secure_source")
        archive_path = tmp_path / "secure.zip"

        writer = ZipArchiveWriter(archive_path, password="s3cr3t!")
        writer.add_files([src])
        writer.close()

        reader = ZipArchiveReader(archive_path, password="s3cr3t!")
        entries = reader.list_entries()
        assert len(entries) > 0

        dest = tmp_path / "extracted_secure"
        reader.extract_all(dest)
        reader.close()

        assert_tree_equal(src, dest / "secure_source")

    def test_password_zip_is_really_encrypted(self, tmp_path: pathlib.Path):
        # 암호를 지정해 만든 zip은 틀린 암호/무암호로는 내용물을 꺼낼 수 없어야 한다.
        src = make_sample_source_tree(tmp_path, name="secure_source")
        archive_path = tmp_path / "really_secure.zip"

        writer = ZipArchiveWriter(archive_path, password="s3cr3t!")
        writer.add_files([src])
        writer.close()

        for bad_password in ("wrong-password", None):
            reader = ZipArchiveReader(archive_path, password=bad_password)
            dest = tmp_path / f"should_fail_{bad_password}"
            with pytest.raises(InvalidPasswordError):
                reader.extract_all(dest)
            reader.close()
            # 암호가 틀렸으면 파일이 하나라도 평문으로 남으면 안 된다.
            assert not any(dest.rglob("*")) if dest.exists() else True

    def test_extract_one_extracts_single_entry(self, tmp_path: pathlib.Path):
        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "one.zip"

        writer = ZipArchiveWriter(archive_path)
        writer.add_files([src])
        writer.close()

        reader = ZipArchiveReader(archive_path)
        dest = tmp_path / "extracted_one"
        reader.extract_one("source/a.txt", dest)
        reader.close()

        assert (dest / "source" / "a.txt").read_text(encoding="utf-8") == "hello a"
        assert not (dest / "source" / "b.txt").exists()


class TestZipProgressCallback:
    def test_extract_all_calls_progress_callback(self, tmp_path: pathlib.Path):
        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "progress.zip"

        writer = ZipArchiveWriter(archive_path)
        writer.add_files([src])
        writer.close()

        calls: list[tuple[str, int, int]] = []

        def on_progress(name: str, done: int, total: int) -> None:
            calls.append((name, done, total))

        reader = ZipArchiveReader(archive_path)
        reader.extract_all(tmp_path / "extracted_progress", on_progress=on_progress)
        reader.close()

        assert len(calls) > 0
        last_name, last_done, last_total = calls[-1]
        assert last_done == last_total

        # 진행률 단위는 "엔트리 개수"가 아니라 "바이트"다. 6GB짜리 파일 하나를
        # 푸는 동안 막대가 제자리에 멈춰 있지 않게 하려면 엔트리 안에서도 보고해야
        # 하고, 그러면 개수로는 비율을 만들 수 없다.
        expected_total = sum(
            entry.size for entry in reader_entries(archive_path) if not entry.is_dir
        )
        assert last_total == expected_total
        # 진행량은 뒤로 가지 않는다.
        assert all(
            earlier[1] <= later[1] for earlier, later in zip(calls, calls[1:])
        ), calls

    def test_add_files_reports_progress_in_bytes_within_one_file(
        self, tmp_path: pathlib.Path
    ):
        """파일 하나를 압축하는 동안에도 진행률이 올라와야 한다.

        엔트리 개수로 세면 6GB짜리 동영상 하나를 압축할 때 total이 1이라 끝날
        때까지 0%에 멈춰 있다. 사용자 눈에는 고장과 구분되지 않는다.
        """
        src = tmp_path / "big.bin"
        # 압축되지 않는 데이터로 크기를 유지한다(동영상과 같은 조건).
        src.write_bytes(os.urandom(4 * 1024 * 1024))
        archive_path = tmp_path / "one_file.zip"

        calls: list[tuple[str, int, int]] = []
        writer = ZipArchiveWriter(archive_path)
        writer.add_files([src], on_progress=lambda *a: calls.append(a))
        writer.close()

        assert len(calls) > 1, f"파일 하나짜리인데 중간 보고가 없다: {calls}"
        assert calls[-1][1] == calls[-1][2] == src.stat().st_size
        assert all(
            earlier[1] <= later[1] for earlier, later in zip(calls, calls[1:])
        ), calls

    def test_streamed_write_keeps_encryption_and_compression_level(
        self, tmp_path: pathlib.Path
    ):
        """진행률을 위해 직접 엔트리를 열어 쓰더라도 설정이 조용히 빠지면 안 된다.

        ZipInfo.from_file은 compress_type을 STORED로 두기 때문에, 다시 넣어 주지
        않으면 압축 수준이 무시된다. 암호도 마찬가지로 적용돼야 한다.
        """
        src = tmp_path / "payload.bin"
        src.write_bytes(b"repeat " * 20000)

        encrypted = tmp_path / "enc.zip"
        writer = ZipArchiveWriter(encrypted, password="pw123")
        writer.add_files([src])
        writer.close()

        with pyzipper.AESZipFile(encrypted) as zf:
            info = zf.infolist()[0]
            assert info.flag_bits & 0x1, "암호화 플래그가 없다"
            assert info.wz_aes_version is not None, "AES가 적용되지 않았다"
            assert info.compress_type == zipfile.ZIP_DEFLATED
            zf.setpassword(b"pw123")
            assert zf.read("payload.bin") == src.read_bytes()

        stored = tmp_path / "stored.zip"
        writer = ZipArchiveWriter(stored, compression_level=CompressionLevel.STORE)
        writer.add_files([src])
        writer.close()
        with zipfile.ZipFile(stored) as zf:
            assert zf.infolist()[0].compress_type == zipfile.ZIP_STORED

    def test_precompressed_entries_are_stored_but_others_are_compressed(
        self, tmp_path: pathlib.Path
    ):
        """이미 압축된 형식은 저장으로, 나머지는 압축해서 넣는다.

        x265 영상에 deflate를 돌리면 실측 29MB/s를 써서 1.6%를 아낀다. 같은 파일을
        저장으로 넣으면 몇 배 빠르게 끝난다. 반디집·7-Zip도 같은 판단을 한다.
        """
        video = tmp_path / "영화.mkv"
        video.write_bytes(os.urandom(256 * 1024))
        text = tmp_path / "메모.txt"
        # 적당히 압축되는 텍스트. 너무 단조로우면 압축률이 수백 배가 되어
        # 해제할 때 압축폭탄 가드에 걸린다.
        lines = [f"{index}번째 줄 내용입니다" for index in range(2000)]
        text.write_bytes("\n".join(lines).encode("utf-8"))

        archive_path = tmp_path / "mixed.zip"
        writer = ZipArchiveWriter(archive_path)
        writer.add_files([video, text])
        writer.close()

        with zipfile.ZipFile(archive_path) as zf:
            methods = {info.filename: info.compress_type for info in zf.infolist()}
        assert methods["영화.mkv"] == zipfile.ZIP_STORED
        assert methods["메모.txt"] == zipfile.ZIP_DEFLATED

        # 어느 쪽이든 내용은 그대로 돌아와야 한다.
        destination = tmp_path / "out"
        reader = ZipArchiveReader(archive_path)
        reader.extract_all(destination)
        reader.close()
        assert (destination / "영화.mkv").read_bytes() == video.read_bytes()
        assert (destination / "메모.txt").read_bytes() == text.read_bytes()

    def test_maximum_level_still_compresses_precompressed_entries(
        self, tmp_path: pathlib.Path
    ):
        """사용자가 "최대 압축"을 직접 골랐으면 그 의사를 존중한다."""
        video = tmp_path / "영화.mkv"
        video.write_bytes(b"repeat " * 5000)

        archive_path = tmp_path / "max.zip"
        writer = ZipArchiveWriter(archive_path, compression_level=CompressionLevel.MAXIMUM)
        writer.add_files([video])
        writer.close()

        with zipfile.ZipFile(archive_path) as zf:
            assert zf.infolist()[0].compress_type == zipfile.ZIP_DEFLATED

    def test_encrypted_precompressed_entry_is_still_encrypted(
        self, tmp_path: pathlib.Path
    ):
        """저장으로 넣더라도 암호화는 그대로 적용돼야 한다."""
        video = tmp_path / "영화.mkv"
        video.write_bytes(os.urandom(64 * 1024))

        archive_path = tmp_path / "enc.zip"
        writer = ZipArchiveWriter(archive_path, password="pw123")
        writer.add_files([video])
        writer.close()

        with pyzipper.AESZipFile(archive_path) as zf:
            info = zf.infolist()[0]
            assert info.compress_type == zipfile.ZIP_STORED
            assert info.wz_aes_version is not None, "저장 엔트리에 AES가 빠졌다"
            zf.setpassword(b"pw123")
            assert zf.read("영화.mkv") == video.read_bytes()

    def test_add_files_calls_progress_callback(self, tmp_path: pathlib.Path):
        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "write_progress.zip"

        calls: list[tuple[str, int, int]] = []

        def on_progress(name: str, done: int, total: int) -> None:
            calls.append((name, done, total))

        writer = ZipArchiveWriter(archive_path)
        writer.add_files([src], on_progress=on_progress)
        writer.close()

        assert len(calls) > 0


class _Cp949ZipInfo(zipfile.ZipInfo):
    """UTF-8 플래그 없이 cp949 바이트로 파일명을 기록하는 레거시 zip 재현용.

    표준 zipfile은 비ASCII 이름을 쓰면 무조건 UTF-8 플래그를 세우므로, 알집/구형
    도구가 만드는 "cp949 바이트 + 플래그 없음" zip은 내부 인코딩 훅을 오버라이드해야만
    테스트에서 재현할 수 있다(비공개 API지만 테스트 전용이라 허용).
    """

    def _encodeFilenameFlags(self):  # noqa: N802 - zipfile 내부 훅 이름 유지
        return self.filename.encode("cp949"), self.flag_bits


class TestZipLegacyKoreanFilenames:
    def _make_legacy_zip(self, tmp_path: pathlib.Path) -> pathlib.Path:
        archive_path = tmp_path / "legacy.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            info = _Cp949ZipInfo("한글폴더/보고서.txt")
            zf.writestr(info, "내용".encode("utf-8"))
        return archive_path

    def test_list_entries_decodes_cp949_names(self, tmp_path: pathlib.Path):
        # 알집 등이 만든 레거시 zip은 파일명이 cp949 바이트인데, zipfile이 cp437로
        # 잘못 디코딩해 한글이 깨진다. 반디집처럼 자동 감지해서 복원해야 한다.
        archive_path = self._make_legacy_zip(tmp_path)

        reader = ZipArchiveReader(archive_path)
        names = {e.name for e in reader.list_entries()}
        reader.close()

        assert "한글폴더/보고서.txt" in names

    def test_extract_all_writes_decoded_korean_paths(self, tmp_path: pathlib.Path):
        archive_path = self._make_legacy_zip(tmp_path)
        dest = tmp_path / "extracted"

        reader = ZipArchiveReader(archive_path)
        reader.extract_all(dest)
        reader.close()

        target = dest / "한글폴더" / "보고서.txt"
        assert target.read_text(encoding="utf-8") == "내용"

    def test_utf8_flagged_names_are_untouched(self, tmp_path: pathlib.Path):
        # 정상 UTF-8 zip(플래그 있음)은 재판별 대상이 아니어야 한다(회귀 방지).
        archive_path = tmp_path / "utf8.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("한글.txt", "ok")

        reader = ZipArchiveReader(archive_path)
        names = {e.name for e in reader.list_entries()}
        reader.close()

        assert names == {"한글.txt"}


class TestZipCorruptedArchive:
    def test_corrupted_zip_raises_corrupted_archive_error(self, tmp_path: pathlib.Path):
        # 라이브러리 예외(BadZipFile)가 그대로 새어 나가면 CLI가 traceback을 뿜는다.
        # 어댑터가 도메인 예외로 변환해야 presentation 계층이 일관되게 안내할 수 있다.
        broken = tmp_path / "broken.zip"
        broken.write_bytes(b"PK\x03\x04" + b"\x00" * 32)

        with pytest.raises(CorruptedArchiveError):
            ZipArchiveReader(broken)


class TestZipSecurityRegression:
    def test_extract_all_rejects_zip_slip_and_writes_nothing(self, tmp_path: pathlib.Path):
        # zipfile을 직접 사용해 '../evil.txt' 라는 악성 엔트리를 가진 zip을 만든다.
        malicious_path = tmp_path / "evil.zip"
        with zipfile.ZipFile(malicious_path, "w") as zf:
            zf.writestr("safe.txt", "safe content")
            zf.writestr("../evil.txt", "evil content")

        dest = tmp_path / "extract_here"
        reader = ZipArchiveReader(malicious_path)
        with pytest.raises(UnsafeArchiveEntryError):
            reader.extract_all(dest)
        reader.close()

        # all-or-nothing: 목적지 디렉터리 자체가 생성되지 않아야 하고,
        # dest.parent(=tmp_path) 밖으로 유출된 evil.txt도 없어야 한다.
        assert not dest.exists()
        assert not (tmp_path / "evil.txt").exists()

    def test_extract_one_rejects_zip_slip(self, tmp_path: pathlib.Path):
        malicious_path = tmp_path / "evil_one.zip"
        with zipfile.ZipFile(malicious_path, "w") as zf:
            zf.writestr("../../evil.txt", "evil content")

        dest = tmp_path / "extract_here_one"
        reader = ZipArchiveReader(malicious_path)
        with pytest.raises(UnsafeArchiveEntryError):
            reader.extract_one("../../evil.txt", dest)
        reader.close()

        assert not (tmp_path.parent / "evil.txt").exists()


class TestZipVolumes:
    def _make_incompressible_source(self, tmp_path: pathlib.Path) -> pathlib.Path:
        # 랜덤 바이트는 압축되지 않으므로 볼륨 크기 계산이 예측 가능하다.
        import os

        src = tmp_path / "blob"
        src.mkdir()
        (src / "data.bin").write_bytes(os.urandom(300_000))
        return src

    def test_split_round_trip_creates_three_digit_volumes(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import VolumeSize

        src = self._make_incompressible_source(tmp_path)
        archive_path = tmp_path / "out.zip"

        writer = ZipArchiveWriter(archive_path, volume_size=VolumeSize(bytes=100_000))
        writer.add_files([src])
        writer.close()

        assert not archive_path.exists()
        volumes = sorted(p.name for p in tmp_path.glob("out.zip.*"))
        assert volumes[:2] == ["out.zip.001", "out.zip.002"]
        assert writer.output_path == archive_path.with_name("out.zip.001")
        assert writer.volume_count == len(volumes)

        reader = ZipArchiveReader(writer.output_path)
        dest = tmp_path / "extracted"
        reader.extract_all(dest)
        reader.close()
        assert_tree_equal(src, dest / "blob")

    def test_single_volume_result_drops_001_suffix(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import VolumeSize

        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "out.zip"

        writer = ZipArchiveWriter(archive_path, volume_size=VolumeSize.from_megabytes(10))
        writer.add_files([src])
        writer.close()

        assert archive_path.exists()
        assert list(tmp_path.glob("out.zip.*")) == []
        assert writer.output_path == archive_path
        assert writer.volume_count == 1

        reader = ZipArchiveReader(archive_path)
        assert {e.name for e in reader.list_entries()} >= {"source/a.txt"}
        reader.close()

    def test_split_with_password_round_trip(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import VolumeSize

        src = self._make_incompressible_source(tmp_path)
        archive_path = tmp_path / "secret.zip"

        writer = ZipArchiveWriter(
            archive_path, password="pw", volume_size=VolumeSize(bytes=100_000)
        )
        writer.add_files([src])
        writer.close()

        reader = ZipArchiveReader(writer.output_path, password="pw")
        dest = tmp_path / "extracted"
        reader.extract_all(dest)
        reader.close()
        assert_tree_equal(src, dest / "blob")

    def test_missing_later_volume_raises_corrupted(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import VolumeSize

        src = self._make_incompressible_source(tmp_path)
        archive_path = tmp_path / "out.zip"
        writer = ZipArchiveWriter(archive_path, volume_size=VolumeSize(bytes=100_000))
        writer.add_files([src])
        writer.close()
        # 마지막 볼륨(중앙 디렉터리가 들어 있는 조각)을 지우면 zip으로 열 수 없어야 한다.
        sorted(tmp_path.glob("out.zip.*"))[-1].unlink()

        with pytest.raises(CorruptedArchiveError):
            ZipArchiveReader(writer.output_path)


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
    archive_path = tmp_path / f"{stem}.zip"

    writer = ZipArchiveWriter(archive_path, volume_size=VolumeSize(bytes=100_000))
    writer.add_files([src])
    writer.close()

    assert writer.output_path == archive_path.with_name(f"{stem}.zip.001")
    assert writer.volume_count >= 3

    reader = ZipArchiveReader(writer.output_path)
    names = {e.name.replace("\\", "/") for e in reader.list_entries()}
    assert "blob/data.bin" in names
    dest = tmp_path / "extracted"
    reader.extract_all(dest)
    reader.close()
    assert_tree_equal(src, dest / "blob")
