"""volume_io.py 테스트 - 볼륨 이름 규칙과 단일 볼륨 정리 규칙을 검증한다."""
from __future__ import annotations

import os
import pathlib

import pytest

from packnine.domain.value_objects import VolumeSize
from packnine.infrastructure import volume_io


def test_first_volume_detection_is_case_insensitive():
    assert volume_io.is_first_volume(pathlib.Path("a.7z.001"))
    assert volume_io.is_first_volume(pathlib.Path("A.ZIP.001"))
    assert not volume_io.is_first_volume(pathlib.Path("a.7z.002"))
    assert not volume_io.is_first_volume(pathlib.Path("a.7z"))


def test_strip_volume_suffix_only_removes_three_digit_suffix():
    assert volume_io.strip_volume_suffix(pathlib.Path("x/a.zip.001")) == pathlib.Path("x/a.zip")
    assert volume_io.strip_volume_suffix(pathlib.Path("a.zip")) == pathlib.Path("a.zip")
    # 버전 번호 같은 4자리는 볼륨 접미사가 아니다.
    assert volume_io.strip_volume_suffix(pathlib.Path("a.zip.0001")) == pathlib.Path("a.zip.0001")


def test_write_produces_three_digit_volumes_and_reads_back(tmp_path: pathlib.Path):
    base = tmp_path / "out.bin"
    payload = os.urandom(250_000)

    with volume_io.open_volume_target(base, VolumeSize(bytes=100_000)) as target:
        target.write(payload)

    volumes = volume_io.list_volumes(base)
    assert [v.name for v in volumes] == ["out.bin.001", "out.bin.002", "out.bin.003"]
    assert not base.exists()

    with volume_io.open_volume_source(volumes[0]) as source:
        assert source.read() == payload


def test_finalize_renames_single_volume_to_plain_archive(tmp_path: pathlib.Path):
    base = tmp_path / "small.bin"
    with volume_io.open_volume_target(base, VolumeSize.from_megabytes(1)) as target:
        target.write(b"tiny")

    output_path, count = volume_io.finalize_volumes(base)

    assert count == 1
    assert output_path == base
    assert base.read_bytes() == b"tiny"
    assert volume_io.list_volumes(base) == []


def test_finalize_keeps_multiple_volumes_and_returns_first(tmp_path: pathlib.Path):
    base = tmp_path / "big.bin"
    with volume_io.open_volume_target(base, VolumeSize(bytes=10)) as target:
        target.write(b"0123456789abcdef")

    output_path, count = volume_io.finalize_volumes(base)

    assert count == 2
    assert output_path == base.with_name("big.bin.001")


def test_open_target_removes_stale_volumes_from_previous_run(tmp_path: pathlib.Path):
    base = tmp_path / "out.bin"
    stale = base.with_name("out.bin.007")
    stale.write_bytes(b"old")

    with volume_io.open_volume_target(base, VolumeSize.from_megabytes(1)) as target:
        target.write(b"new")

    assert not stale.exists()


def test_finalize_without_volumes_raises(tmp_path: pathlib.Path):
    with pytest.raises(FileNotFoundError):
        volume_io.finalize_volumes(tmp_path / "nothing.bin")


# 볼륨 이름에 glob 메타문자가 들어가면 안 된다는 가정을 하지 않는다. 0.14.0까지는
# `Alan Wake 2 - Deluxe Edition [EGS-Rip] by Ksenia`처럼 대괄호가 든 이름의 분할 압축이
# 조각은 정상으로 만들어 놓고 "생성된 볼륨 파일이 없습니다"로 실패했고, 그 .001은 열지도
# 못했다(list_volumes와 multivolumefile 읽기가 이름을 glob 패턴으로 썼기 때문).
_WINDOWS_FORBIDS = pytest.mark.skipif(
    os.name == "nt", reason="Windows 파일 이름에는 * ? 를 쓸 수 없다"
)
_GLOB_META_NAMES = [
    pytest.param("Alan Wake 2 - Deluxe Edition [EGS-Rip] by Ksenia.7z", id="brackets"),
    pytest.param("[a-z].zip", id="char-range"),
    pytest.param("pack{1,2} [!x].bin", id="braces-negation"),
    pytest.param("star*.bin", id="asterisk", marks=_WINDOWS_FORBIDS),
    pytest.param("what?.bin", id="question", marks=_WINDOWS_FORBIDS),
]


@pytest.mark.parametrize("name", _GLOB_META_NAMES)
def test_volumes_with_glob_metacharacters_round_trip(tmp_path: pathlib.Path, name: str):
    base = tmp_path / name
    payload = os.urandom(250_000)

    with volume_io.open_volume_target(base, VolumeSize(bytes=100_000)) as target:
        target.write(payload)

    volumes = volume_io.list_volumes(base)
    assert [v.name for v in volumes] == [f"{name}.001", f"{name}.002", f"{name}.003"]

    with volume_io.open_volume_source(volumes[0]) as source:
        assert source.read() == payload

    output_path, count = volume_io.finalize_volumes(base)
    assert (output_path, count) == (base.with_name(f"{name}.001"), 3)


@pytest.mark.parametrize("name", _GLOB_META_NAMES)
def test_stale_volumes_with_glob_metacharacters_are_removed(tmp_path: pathlib.Path, name: str):
    base = tmp_path / name
    stale = base.with_name(f"{name}.007")
    stale.write_bytes(b"old")

    with volume_io.open_volume_target(base, VolumeSize.from_megabytes(1)) as target:
        target.write(b"new")

    assert not stale.exists()


def test_list_volumes_does_not_match_similar_names_through_glob(tmp_path: pathlib.Path):
    # 이름이 패턴으로 읽히면 `[ab].7z`가 `a.7z.001`을 자기 볼륨으로 집어 온다.
    (tmp_path / "a.7z.001").write_bytes(b"other archive")
    base = tmp_path / "[ab].7z"

    assert volume_io.list_volumes(base) == []


def test_reading_ignores_sibling_files_that_are_not_volumes(tmp_path: pathlib.Path):
    # multivolumefile은 `이름.*`를 전부 볼륨으로 이어 붙여, 옆에 놓인 `이름.7z.txt` 같은
    # 파일이 아카이브 끝에 섞여 들어갔다.
    base = tmp_path / "out.bin"
    with volume_io.open_volume_target(base, VolumeSize(bytes=10)) as target:
        target.write(b"0123456789abcdef")
    (tmp_path / "out.bin.txt").write_bytes(b"NOTE")
    (tmp_path / "out.bin.001.bak").write_bytes(b"BACKUP")

    assert [v.name for v in volume_io.list_volumes(base)] == ["out.bin.001", "out.bin.002"]
    with volume_io.open_volume_source(base.with_name("out.bin.001")) as source:
        assert source.read() == b"0123456789abcdef"


def test_list_volumes_orders_numerically_past_999(tmp_path: pathlib.Path):
    # multivolumefile은 999 다음을 .1000으로 쓴다. 문자열 정렬이면 .1000이 .101 앞에 온다.
    for suffix in ("001", "002", "101", "999", "1000"):
        (tmp_path / f"big.7z.{suffix}").write_bytes(b"x")

    names = [v.name for v in volume_io.list_volumes(tmp_path / "big.7z")]

    assert names == ["big.7z.001", "big.7z.002", "big.7z.101", "big.7z.999", "big.7z.1000"]
