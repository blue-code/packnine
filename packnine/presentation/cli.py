"""PackNine CLI 진입점.

서브커맨드 없이 실행하면 GUI를 띄우고, 서브커맨드가 있으면 해당 유스케이스
서비스(application 계층)를 호출한다. presentation 계층은 application 서비스만
호출하고 infrastructure 어댑터를 직접 import하지 않는다(계층 경계 유지).
"""
from __future__ import annotations

import argparse
import datetime
import os
import pathlib
import subprocess
import sys
import tempfile
import traceback

# 여러 아카이브를 한꺼번에 풀 때 결과를 보여주려 탐색기 창을 몇 개까지 열지 상한.
# 이보다 많으면 창이 우수수 떠서 오히려 방해가 되므로 이 개수까지만 연다.
_MAX_REVEAL_WINDOWS = 3


def _log_dir() -> pathlib.Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return pathlib.Path(base) / "PackNine"


def _log_debug(message: str) -> None:
    """실행 기록/오류를 로그 파일에 남긴다(탐색기 우클릭처럼 콘솔이 없을 때 진단용).

    windowed exe는 콘솔이 없어 오류가 나면 조용히 죽어버려 "아무 반응 없음"으로 보인다.
    무엇을 인자로 받았고 어디서 실패했는지 파일에 남겨야 원인을 추적할 수 있다.
    로깅 자체의 실패가 프로그램을 죽여서는 안 되므로 모든 예외를 삼킨다.
    """
    try:
        log_dir = _log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_dir / "packnine-debug.log", "a", encoding="utf-8") as f:
            f.write(f"{stamp} {message}\n")
    except Exception:
        pass


def _show_message_box(title: str, message: str) -> None:
    """콘솔이 없는(탐색기 우클릭) 실행에서 사용자에게 오류/안내를 보이게 띄운다.

    조용히 죽는 것보다 무엇이든 보이는 게 낫다. 나머지 GUI와 동일하게 PySide6를 쓴다.
    다이얼로그 표시 자체가 실패하더라도(예: 디스플레이 없음) 원래 오류 처리를 막지 않도록
    모든 예외를 삼킨다.
    """
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.critical(None, title, message)
    except Exception:
        pass

from packnine.application import smart_naming
from packnine.application.compress_service import CompressService
from packnine.application.context_menu_service import ContextMenuService
from packnine.application.extract_service import ExtractService
from packnine.application.inspect_service import InspectService
from packnine.domain.exceptions import (
    CorruptedArchiveError,
    ExternalToolMissingError,
    InvalidPasswordError,
    InsufficientDiskSpaceError,
    UnsafeArchiveEntryError,
    UnsupportedFormatError,
)
from packnine.domain.file_filter import ExcludeFilter
from packnine.domain.value_objects import CompressionLevel, DuplicatePolicy, VolumeSize


def _add_conflict_option(parser: argparse.ArgumentParser) -> None:
    """해제 계열 서브커맨드에 공통으로 붙는 중복 파일 처리 옵션.

    기본값은 overwrite다 - 이 옵션이 생기기 전의 동작이라 스크립트가 깨지지 않는다.
    """
    parser.add_argument(
        "--on-conflict",
        choices=[policy.value for policy in DuplicatePolicy],
        default=DuplicatePolicy.OVERWRITE.value,
        help="목적지에 같은 이름의 파일이 있을 때: overwrite(덮어쓰기, 기본) / "
        "skip(건너뛰기) / rename(둘 다 남기기)",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="packnine", description="PackNine - 압축/해제 데스크톱 프로그램"
    )
    subparsers = parser.add_subparsers(dest="command")

    compress_parser = subparsers.add_parser("compress", help="파일/폴더를 압축한다")
    compress_parser.add_argument("sources", nargs="+", help="압축할 파일/폴더 경로들")
    compress_parser.add_argument("-o", "--output", required=True, help="출력 아카이브 경로")
    compress_parser.add_argument("--password", default=None, help="암호화 비밀번호")
    compress_parser.add_argument(
        "--exclude",
        default=None,
        metavar="패턴",
        help="압축에서 제외할 패턴(쉼표 구분). 예: --exclude \".git,node_modules,*.tmp\"",
    )
    compress_parser.add_argument(
        "--level",
        type=int,
        default=int(CompressionLevel.NORMAL),
        choices=range(0, 10),
        metavar="0-9",
        help="압축 강도 (0=저장, 9=최대)",
    )
    compress_parser.add_argument(
        "--volume-size",
        type=int,
        default=None,
        metavar="MB",
        help="분할 압축: 볼륨 하나의 최대 크기(MB). ZIP/7Z만 지원하며 결과는 출력경로.001, .002 ...",
    )
    compress_parser.add_argument(
        "--threads",
        type=int,
        default=None,
        metavar="N",
        help="7z 압축에 쓸 스레드 수(기본: 물리 코어 수, 남은 메모리가 부족하면 자동으로 줄임)",
    )

    extract_parser = subparsers.add_parser("extract", help="아카이브를 해제한다")
    extract_parser.add_argument("archive", help="해제할 아카이브 경로")
    extract_parser.add_argument("-d", "--destination", required=True, help="해제 대상 폴더")
    extract_parser.add_argument("--password", default=None, help="암호화 비밀번호")
    _add_conflict_option(extract_parser)

    list_parser = subparsers.add_parser("list", help="아카이브 내용을 목록으로 출력한다")
    list_parser.add_argument("archive", help="조회할 아카이브 경로")
    list_parser.add_argument("--password", default=None, help="암호화 비밀번호")

    # 반디집 "알아서 압축"/"알아서 압축풀기"에 대응하는 원클릭 서브커맨드.
    # 목적지 경로를 사용자가 지정하지 않고 smart_naming이 자동으로 정한다.
    smart_compress_parser = subparsers.add_parser(
        "smart-compress", help="목적지를 자동으로 정해 바로 압축한다(알아서 압축)"
    )
    smart_compress_parser.add_argument("sources", nargs="+", help="압축할 파일/폴더 경로들")
    smart_compress_parser.add_argument("--password", default=None, help="암호화 비밀번호")
    smart_compress_parser.add_argument(
        "--level",
        type=int,
        default=int(CompressionLevel.NORMAL),
        choices=range(0, 10),
        metavar="0-9",
        help="압축 강도 (0=저장, 9=최대)",
    )
    smart_compress_parser.add_argument(
        "--dest-dir",
        default=None,
        help="자동 계산된 파일명을 이 디렉터리 아래에 둔다(없으면 원본과 같은 위치)",
    )
    smart_compress_parser.add_argument(
        "--each",
        action="store_true",
        help="선택한 항목들을 하나로 묶지 않고 항목별로 각각 압축한다(각각 압축하기)",
    )
    smart_compress_parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        help="--each 시 동시에 압축할 항목 수(기본: CPU 코어 수에 맞춰 자동)",
    )

    # 우클릭 "PackNine으로 압축하기..." - 즉시 압축(smart-compress)과 달리 옵션 창을 띄운다.
    compress_dialog_parser = subparsers.add_parser(
        "compress-dialog",
        help="압축 옵션 창을 띄워 포맷/강도/비밀번호를 고른 뒤 압축한다(우클릭 메뉴용)",
    )
    compress_dialog_parser.add_argument("sources", nargs="+", help="압축할 파일/폴더 경로들")
    compress_dialog_parser.add_argument(
        "--no-collect",
        action="store_true",
        help="다중 선택 병합(대표 프로세스 대기)을 건너뛴다 - 단독 실행/테스트용",
    )

    smart_extract_parser = subparsers.add_parser(
        "smart-extract", help="아카이브 내용에 맞춰 해제 위치를 자동으로 정한다(알아서 압축풀기)"
    )
    smart_extract_parser.add_argument("archives", nargs="+", help="해제할 아카이브 경로들")
    smart_extract_parser.add_argument("--password", default=None, help="암호화 비밀번호")
    smart_extract_parser.add_argument(
        "--dest-dir",
        default=None,
        help="해제 기준 폴더(base_destination). 없으면 각 아카이브와 같은 폴더를 사용",
    )
    _add_conflict_option(smart_extract_parser)
    smart_extract_parser.add_argument(
        "--here",
        action="store_true",
        help="내용과 무관하게 기준 폴더에 바로 푼다(하위 폴더를 만들지 않음 - 여기에 풀기)",
    )

    context_menu_parser = subparsers.add_parser(
        "register-context-menu", help="탐색기 우클릭 메뉴/파일 연결을 등록·해제한다(설치 프로그램이 호출)"
    )
    context_menu_parser.add_argument(
        "--unregister", action="store_true", help="등록된 메뉴/파일 연결을 제거한다"
    )

    # 파일 연결(더블클릭) 시 탐색기가 실행하는 명령. GUI를 띄우고 그 아카이브를 바로 연다.
    open_parser = subparsers.add_parser(
        "open", help="아카이브를 GUI로 열어 내용을 보여준다(더블클릭 파일 연결용)"
    )
    open_parser.add_argument("archive", help="열 아카이브 경로")

    return parser


def _compression_level_from_int(value: int) -> CompressionLevel:
    # CompressionLevel은 STORE/FASTEST/NORMAL/MAXIMUM 몇 개 값만 있는 IntEnum이라
    # 임의 정수(0-9)를 그대로 만들 수 없으므로 구간별로 가장 가까운 값에 매핑한다.
    if value <= CompressionLevel.STORE:
        return CompressionLevel.STORE
    if value <= CompressionLevel.FASTEST:
        return CompressionLevel.FASTEST
    if value <= CompressionLevel.NORMAL:
        return CompressionLevel.NORMAL
    return CompressionLevel.MAXIMUM


def _volume_size_from_args(args: argparse.Namespace) -> VolumeSize | None:
    """--volume-size(MB)를 VolumeSize로 바꾼다. 0 이하면 ValueError가 그대로 올라온다.

    SystemExit로 끝내지 않는다 - main()은 콘솔이 없을 때 SystemExit를 모달 메시지 박스로
    바꾸므로, 값 검증 실패는 다른 입력 오류처럼 stderr 안내 + 종료 코드 1로 처리한다.
    """
    megabytes = getattr(args, "volume_size", None)
    if megabytes is None:
        return None
    return VolumeSize.from_megabytes(megabytes)


def _describe_output(manifest) -> str:
    """압축 결과 메시지에 쓸 출력 경로 문구. 분할됐으면 볼륨 수를 함께 알린다."""
    if manifest.volume_count > 1:
        return f"{manifest.archive_path} 외 {manifest.volume_count - 1}개 볼륨"
    return str(manifest.archive_path)


def _cmd_compress(args: argparse.Namespace) -> int:
    service = CompressService()
    sources = [pathlib.Path(p) for p in args.sources]
    destination = pathlib.Path(args.output)
    try:
        volume_size = _volume_size_from_args(args)
    except ValueError as exc:
        print(f"오류: --volume-size 값이 올바르지 않습니다 - {exc}", file=sys.stderr)
        return 1
    if args.threads is not None and args.threads < 1:
        # volume-size와 같은 이유로 SystemExit 대신 stderr 안내 + 종료 코드 1.
        print(f"오류: --threads 값은 1 이상이어야 합니다 - {args.threads}", file=sys.stderr)
        return 1
    manifest = service.compress(
        sources,
        destination,
        password=args.password,
        compression_level=_compression_level_from_int(args.level),
        volume_size=volume_size,
        exclude_filter=ExcludeFilter.from_text(args.exclude),
        threads=args.threads,
    )
    print(f"압축 완료: {len(manifest.entries)}개 항목, 출력 경로: {_describe_output(manifest)}")
    return 0


def _cmd_extract(args: argparse.Namespace) -> int:
    service = ExtractService()
    archive_path = pathlib.Path(args.archive)
    destination = pathlib.Path(args.destination)
    manifest = service.extract(
        archive_path,
        destination,
        password=args.password,
        duplicate_policy=DuplicatePolicy(args.on_conflict),
    )
    print(f"압축 해제 완료: {len(manifest.entries)}개 항목, 대상 경로: {destination}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    service = InspectService()
    manifest = service.list_contents(pathlib.Path(args.archive), password=args.password)

    name_width = max((len(e.name) for e in manifest.entries), default=4)
    name_width = max(name_width, 4)
    header = f"{'이름':<{name_width}}  {'크기':>12}  {'압축크기':>12}"
    print(header)
    print("-" * len(header))
    for entry in manifest.entries:
        print(f"{entry.name:<{name_width}}  {entry.size:>12}  {entry.compressed_size:>12}")
    print("-" * len(header))
    print(f"총 {len(manifest.entries)}개 항목")
    return 0


def _has_console() -> bool:
    """터미널에 연결되어 있는지 안전하게 확인한다.

    PyInstaller로 windowed(console=False) 빌드된 exe를 탐색기 우클릭 메뉴처럼
    부모 콘솔 없이 실행하면 sys.stdout 자체가 None이 되어 .isatty() 호출이
    AttributeError를 던진다 - 콘솔이 없는데도 예외가 잡히지 않고 조용히 죽어
    "아무 반응이 없는" 것처럼 보이는 버그였다. 여기서 모든 예외를 콘솔 없음으로 취급한다.
    """
    try:
        return bool(sys.stdout) and sys.stdout.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _smart_compress_each(args: argparse.Namespace) -> int:
    """선택 항목들을 항목별로 각각 압축한다(반디집 "각각 압축하기" 대응).

    항목끼리 독립적이라 CompressService가 여러 코어에 나눠 동시에 처리한다. 하나가
    실패해도 나머지는 계속 진행하고, 실패가 하나라도 있으면 1을 반환한다.
    """
    service = CompressService()
    level = _compression_level_from_int(args.level)
    dest_dir = pathlib.Path(args.dest_dir) if args.dest_dir else None
    sources = [pathlib.Path(p) for p in args.sources]
    use_gui_progress = not _has_console()

    def run(on_item_done):
        return service.compress_each(
            sources,
            dest_dir=dest_dir,
            password=args.password,
            compression_level=level,
            max_workers=args.jobs,
            on_item_done=on_item_done,
        )

    if use_gui_progress:
        from packnine.presentation.gui import quick_progress

        captured: dict[str, list] = {}

        def operation(on_progress):
            def on_item_done(source, done, total):
                # 병렬이라 항목별 바이트 진행률을 섞어 보여주면 막대가 요동친다.
                # "몇 개 중 몇 개 끝났는지"만 보여주는 쪽이 정확하고 읽기 쉽다.
                on_progress(f"압축 중: {source.name}", done, total)

            captured["results"] = run(on_item_done)

        if not quick_progress.run_with_progress("각각 압축 중...", operation):
            return 1
        results = captured.get("results", [])
        return 1 if any(r.error is not None for r in results) else 0

    results = run(None)
    had_failure = False
    for result in results:
        if result.error is not None:
            print(f"실패: {result.source} - {result.error}")
            had_failure = True
        else:
            entry_count = len(result.manifest.entries) if result.manifest else 0
            print(f"성공: {result.destination} ({entry_count}개 항목)")
    return 1 if had_failure else 0


def _cmd_smart_compress(args: argparse.Namespace) -> int:
    if args.each:
        return _smart_compress_each(args)

    service = CompressService()
    sources = [pathlib.Path(p) for p in args.sources]
    level = _compression_level_from_int(args.level)

    if args.dest_dir:
        # 고급 옵션: 자동 계산된 "파일명"만 재사용하고, 그 파일을 둘 디렉터리는
        # 사용자가 지정한 곳으로 바꾼다(원본 위치 기준 계산은 smart_naming에 맡긴다).
        dest_dir = pathlib.Path(args.dest_dir)
        destination = dest_dir / smart_naming.resolve_smart_compress_destination(sources).name

        def operation(on_progress):
            return service.compress(
                sources,
                destination,
                password=args.password,
                compression_level=level,
                on_progress=on_progress,
            )
    else:
        # 목적지 미리보기(출력 메시지용)는 실제 압축이 일어나기 전에 계산해야
        # smart_compress() 내부에서 다시 계산하는 값과 일치한다(파일이 아직 없으므로
        # 두 번 계산해도 동일한 경로가 나온다).
        destination = smart_naming.resolve_smart_compress_destination(sources)

        def operation(on_progress):
            return service.smart_compress(
                sources,
                password=args.password,
                compression_level=level,
                on_progress=on_progress,
            )

    # 콘솔이 연결되어 있으면(터미널에서 직접 실행) 텍스트로만 결과를 알리고,
    # 콘솔이 없으면(탐색기 우클릭 -> windowed exe) 작은 진행률 창 + 에러 다이얼로그로 대신한다.
    if _has_console():
        manifest = operation(None)
        print(f"압축 완료: {len(manifest.entries)}개 항목, 출력 경로: {destination}")
        return 0

    from packnine.presentation.gui import quick_progress

    ok = quick_progress.run_with_progress("압축 중...", operation)
    return 0 if ok else 1


def _cmd_compress_dialog(args: argparse.Namespace) -> int:
    """압축 옵션 창을 띄워 사용자가 고른 값으로 압축한다(우클릭 "PackNine으로 압축하기...").

    smart-compress가 "확인 없이 바로 zip"이라면 이쪽은 "포맷/압축 강도/비밀번호/출력
    경로를 확인하고 압축"이다(반디집의 "반디집으로 압축하기"에 대응).

    탐색기는 다중 선택 시 항목마다 프로세스를 하나씩 띄우므로(verb 명령이 "%1"),
    그대로 두면 창이 선택 개수만큼 뜬다. selection_collector가 대표 프로세스 하나만
    남기고 나머지 경로를 그 대표에게 합쳐준다.
    """
    from packnine.application import selection_collector

    sources = [pathlib.Path(p) for p in args.sources]
    if not args.no_collect:
        collected = selection_collector.collect_selection([str(p) for p in sources])
        if collected is None:
            _log_debug("compress-dialog: 다른 인스턴스가 대표로 처리하므로 종료")
            return 0
        sources = [pathlib.Path(p) for p in collected]

    from PySide6.QtWidgets import QApplication

    from packnine.presentation.gui import compress_dialog as compress_dialog_module

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)

    # 출력 경로 기본값은 smart-compress와 같은 규칙으로 미리 계산해 채워둔다.
    default_destination = smart_naming.resolve_smart_compress_destination(sources)
    dialog = compress_dialog_module.CompressDialog(
        initial_files=sources, initial_destination=default_destination
    )
    if dialog.exec() != compress_dialog_module.CompressDialog.DialogCode.Accepted:
        return 0

    (
        source_paths,
        destination,
        password,
        compression_level,
        volume_size,
        exclude_filter,
    ) = dialog.get_result()
    service = CompressService()

    def operation(on_progress):
        return service.compress(
            source_paths,
            destination,
            password=password,
            compression_level=compression_level,
            volume_size=volume_size,
            exclude_filter=exclude_filter,
            on_progress=on_progress,
        )

    from packnine.presentation.gui import quick_progress

    ok = quick_progress.run_with_progress("압축 중...", operation)
    return 0 if ok else 1


def _open_extracted_folder(folder: pathlib.Path) -> None:
    """압축이 풀린 폴더를 탐색기로 연다.

    예전에는 `explorer /select`로 부모 폴더를 열고 항목을 선택 표시했는데, 새 폴더를
    만들지 않은 경우에는 "보고 있던 폴더가 그냥 다시 뜨는" 꼴이라 거슬린다는 지적이
    있었다. 이제 호출자가 "새로 만들어진 폴더"일 때만 부르고, 여기서는 그 폴더 자체를
    연다 - 풀린 결과가 바로 보인다.

    실패는 치명적이 아니므로 조용히 넘어간다(비-Windows에는 explorer가 없다).
    """
    try:
        folder = pathlib.Path(folder)
        if not folder.is_dir():
            return
        # explorer.exe는 성공해도 0이 아닌 코드를 반환하므로 check=False가 필수다.
        subprocess.run(["explorer", str(folder)], check=False)  # noqa: S603,S607
    except (OSError, ValueError):
        pass


def _resolve_extract_destination(
    archive_path: pathlib.Path,
    base_destination: pathlib.Path,
    here: bool,
    password: str | None,
) -> pathlib.Path:
    """해제 결과가 놓일 실제 폴더를 확정한다.

    --here("여기에 풀기")는 내용을 보지 않고 기준 폴더 그대로, 기본값("알아서 풀기")은
    아카이브 내용(최상위 항목 수)에 따라 하위 폴더 생성 여부를 smart_naming이 판단한다.
    목적지를 미리 확정해야 해제 후 그 폴더를 열어줄 수 있다.
    """
    if here:
        return base_destination
    manifest = InspectService().list_contents(archive_path, password=password)
    return smart_naming.resolve_smart_extract_destination(
        manifest, archive_path, base_destination
    )


def _cmd_smart_extract(args: argparse.Namespace) -> int:
    service = ExtractService()
    dest_dir = pathlib.Path(args.dest_dir) if args.dest_dir else None
    use_gui_progress = not _has_console()

    if use_gui_progress:
        from packnine.presentation.gui import quick_progress

    had_failure = False
    reveal_targets: list[pathlib.Path] = []
    for archive_str in args.archives:
        archive_path = pathlib.Path(archive_str)
        # --dest-dir이 없으면 각 아카이브와 같은 폴더를 base_destination으로 사용한다.
        base_destination = dest_dir if dest_dir is not None else archive_path.parent

        def _run_extract(password, on_progress, _archive=archive_path, _base=base_destination):
            destination = _resolve_extract_destination(
                _archive, _base, args.here, password
            )
            manifest = service.extract(
                _archive,
                destination,
                password=password,
                on_progress=on_progress,
                duplicate_policy=DuplicatePolicy(args.on_conflict),
            )
            return destination, manifest

        if use_gui_progress:
            # 여러 아카이브를 순차 처리하되, 하나가 실패해도(에러 다이얼로그만 뜨고)
            # 나머지는 계속 진행한다. 암호 아카이브면 비밀번호 입력을 받아 재시도한다.
            captured: dict[str, pathlib.Path] = {}

            def operation_with_password(on_progress, password, _capture=captured, _base=base_destination):
                destination, _ = _run_extract(password, on_progress)
                # 해제가 새 폴더를 만들었을 때만 열어 보여준다. 제자리에 풀었다면
                # 사용자가 이미 보고 있는 폴더라 다시 띄울 이유가 없다.
                if destination != _base:
                    _capture["target"] = destination

            ok = quick_progress.run_extract_with_password_retry(
                f"압축 해제 중: {archive_path.name}",
                operation_with_password,
                archive_name=archive_path.name,
                initial_password=args.password,
            )
            if ok and "target" in captured:
                reveal_targets.append(captured["target"])
            elif not ok:
                had_failure = True
            continue

        try:
            _, manifest = _run_extract(args.password, None)
        except UnsafeArchiveEntryError as exc:
            print(f"실패: {archive_path} - 안전하지 않은 아카이브입니다 ({exc})")
            had_failure = True
        except InsufficientDiskSpaceError as exc:
            print(f"실패: {archive_path} - {exc}")
            had_failure = True
        except InvalidPasswordError as exc:
            print(f"실패: {archive_path} - 비밀번호를 확인하세요 ({exc})")
            had_failure = True
        except CorruptedArchiveError as exc:
            print(f"실패: {archive_path} - 손상된 아카이브입니다 ({exc})")
            had_failure = True
        except ExternalToolMissingError as exc:
            print(f"실패: {archive_path} - 필요한 외부 도구가 없습니다 ({exc})")
            had_failure = True
        except (FileNotFoundError, OSError) as exc:
            print(f"실패: {archive_path} - {exc}")
            had_failure = True
        else:
            print(f"성공: {archive_path} ({len(manifest.entries)}개 항목)")

    # 여러 아카이브를 풀었어도 탐색기 창이 우수수 뜨지 않도록, 중복을 제거하고
    # 최대 몇 개까지만 열어 보여준다(너무 많으면 오히려 방해가 된다).
    seen: set[str] = set()
    unique_targets: list[pathlib.Path] = []
    for target in reveal_targets:
        key = str(target)
        if key not in seen:
            seen.add(key)
            unique_targets.append(target)
    for target in unique_targets[:_MAX_REVEAL_WINDOWS]:
        _open_extracted_folder(target)

    return 1 if had_failure else 0


def _cmd_register_context_menu(args: argparse.Namespace) -> int:
    service = ContextMenuService()
    if args.unregister:
        service.unregister()
        print("PackNine 우클릭 메뉴를 제거했습니다.")
    else:
        service.register()
        print("PackNine 우클릭 메뉴를 등록했습니다.")
    return 0


def main(argv: list[str] | None = None) -> int:
    console = _has_console()
    _log_debug(f"실행 argv={sys.argv!r} console={console}")
    try:
        return _main_inner(argv, console)
    except SystemExit as exc:
        # argparse가 인자 해석에 실패하면 SystemExit(2)를 던지는데, 콘솔이 없으면
        # usage 메시지가 아무데도 안 보이고 조용히 죽는다 - 원인을 알려준다.
        if not console and exc.code not in (0, None):
            _log_debug(f"argparse 실패 code={exc.code} argv={sys.argv!r}")
            _show_message_box(
                "PackNine",
                "명령 인자를 해석하지 못했습니다.\n"
                "탐색기에서 파일 경로가 제대로 전달되지 않았을 수 있습니다.\n\n"
                f"받은 인자: {sys.argv!r}",
            )
        raise
    except Exception as exc:  # noqa: BLE001 - windowed에서 조용히 죽지 않도록 최상위 방어
        _log_debug(f"치명적 오류: {traceback.format_exc()}")
        if not console:
            _show_message_box("PackNine 오류", f"예기치 못한 오류가 발생했습니다:\n\n{exc}")
        raise


def _main_inner(argv: list[str] | None, console: bool) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _log_debug(f"파싱됨 command={getattr(args, 'command', None)}")

    if args.command is None:
        # 디스플레이 없는 환경(CI 등)에서 CLI만 쓸 때 PySide6 임포트 비용/실패를
        # 피하기 위해 GUI 관련 import는 실제로 GUI를 띄울 때만 지연 수행한다.
        from packnine.presentation.gui.main_window import run_gui

        return run_gui()

    if args.command == "open":
        # 파일 연결(더블클릭)로 실행되는 경로 - GUI를 띄우고 그 아카이브를 바로 연다.
        # 아카이브 관련 예외는 MainWindow가 자체적으로 메시지 박스로 처리하므로
        # 여기서 별도로 try/except할 필요가 없다.
        from packnine.presentation.gui.main_window import run_gui

        return run_gui(initial_archive=pathlib.Path(args.archive))

    try:
        if args.command == "compress":
            return _cmd_compress(args)
        if args.command == "extract":
            return _cmd_extract(args)
        if args.command == "list":
            return _cmd_list(args)
        if args.command == "smart-compress":
            return _cmd_smart_compress(args)
        if args.command == "compress-dialog":
            return _cmd_compress_dialog(args)
        if args.command == "smart-extract":
            return _cmd_smart_extract(args)
        if args.command == "register-context-menu":
            return _cmd_register_context_menu(args)
    except RuntimeError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    except UnsafeArchiveEntryError as exc:
        print(f"오류: 안전하지 않은 아카이브입니다 - {exc}", file=sys.stderr)
        return 1
    except InsufficientDiskSpaceError as exc:
        # 보안 경고와 섞으면 사용자가 정상 파일을 악성으로 오해한다.
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    except InvalidPasswordError as exc:
        print(f"오류: 비밀번호를 확인하세요 - {exc}", file=sys.stderr)
        return 1
    except CorruptedArchiveError as exc:
        print(f"오류: 손상된 아카이브입니다 - {exc}", file=sys.stderr)
        return 1
    except ExternalToolMissingError as exc:
        print(f"오류: 필요한 외부 도구가 없습니다 - {exc}", file=sys.stderr)
        return 1
    except UnsupportedFormatError as exc:
        # tar 계열에 --volume-size를 주거나 RAR로 쓰기를 요청한 경우 - 트레이스백 대신 안내한다.
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    except (FileNotFoundError, OSError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
