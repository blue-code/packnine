[Document Path]
\conductor\tracks\track_20261203_sevenzip_parallel\implementation.md

---
트랙ID: track_20261203_sevenzip_parallel
문서경로: \conductor\tracks\track_20261203_sevenzip_parallel\implementation.md
프로젝트명: PackNine
작업일시: 2026-12-03
작성자: Kent
문서유형: Implementation
세션목적: 블록 병렬 LZMA2 압축기 설계와 py7zr 연결 방식
track_status: draft
parent_track: track_20260928_bandizip_superiority
depends_on:
  - track_20261203_sevenzip_parallel (analysis.md)
impact_matrix:
  track_20260909_split_archive: Low
---

## 1. 구현 전략

analysis.md에서 고른 "블록 병렬 LZMA2 + 큰 사전"을 py7zr 압축 체인의 한 단계로 끼운다.
7z 컨테이너(서명 헤더, 폴더·코더 정보, 파일 목록, 분할 볼륨)는 지금처럼 py7zr과
multivolumefile이 쓴다. 우리가 바꾸는 것은 "폴더 하나의 LZMA2 출력 바이트를 누가 만드느냐"뿐이다.

TDD 순서: `test_parallel_lzma2.py`(표준 liblzma 원시 디코더로 풀어 원본과 비교) →
어댑터 테스트(레벨별 코더, 병렬 장착, BCJ 경계, 분할·제외·암호 조합, bsdtar 호환) →
registry/service/CLI 전달 테스트.

## 2. 아키텍처

```
CLI compress --threads N
  └ CompressService.compress(threads=N)          (각각 압축: 코어 수 / 동시 항목 수)
     └ format_registry.get_writer(threads=N)     (7z에만 전달, zip/tar는 무시)
        └ SevenZipArchiveWriter
           ├ build_filters(level, password)      → py7zr filters (7z 헤더의 코더 체인)
           └ _install_parallel_lzma2()           → Folder.compressor.chain[0] 교체
                └ _BcjThenParallelLzma2
                    ├ bcj.BCJEncoder             (스트림 전체, 메인 스레드)
                    └ ParallelLzma2Compressor    (블록 단위, 스레드 풀)
```

## 3. 컴포넌트 설계

### 3-1. `infrastructure/parallel_lzma2.py` (신규)

- `ParallelLzma2Compressor(filters, workers=None, block_size=None, detect_incompressible=True)`
  - `lzma.LZMACompressor`와 같은 `compress(data) -> bytes`, `flush() -> bytes` 계약.
  - 입력을 `block_size`로 잘라 블록마다 `lzma.compress(FORMAT_RAW, [LZMA2])`를 스레드 풀에 넘긴다.
  - 각 블록 출력의 끝 표시(0x00)를 떼고 입력 순서대로 내보낸다. `flush()`가 마지막에 0x00 하나를 붙인다.
    새 인코더의 첫 청크는 항상 "사전 초기화 + 속성" 청크라 이어 붙인 결과가 표준 LZMA2 스트림이다.
  - 대기열은 `workers + 1` 블록으로 묶어 디스크가 빠를 때 메모리가 무한정 늘지 않게 한다.
- `looks_incompressible(block)`: 8곳 x 32KB 표본을 zlib 1단계로 눌러 하나라도 3% 넘게 줄면 False.
- 줄지 않는 블록은 `_CHEAP_LZMA2`(사전 64KB, HC3, depth 1)로 넘긴다. liblzma가 스스로 비압축 청크를
  만든다. 청크 머리를 직접 쓰는 방식(더 빠름)은 바이너리 수동 조립이라 택하지 않았다(analysis 4-4).
- `default_block_size(filter)` = 사전 x 2, `encoder_memory_of(filter)` = 사전 x 6.5(HC)/10.5(BT),
  `default_workers(per_worker_memory)` = min(물리 코어, 남은 메모리 x 3/4 ÷ 스레드당 메모리), 최소 1.

### 3-2. `infrastructure/sevenzip_adapter.py`

- `build_filters(level, password)`:
  - STORE → `[COPY]` (+AES)
  - FASTEST → `[BCJ, LZMA2 프리셋 1]`
  - NORMAL → `[BCJ, LZMA2 사전 32MB, HC4, nice_len 32]`
  - MAXIMUM → `[BCJ, LZMA2 프리셋 9(사전 64MB, BT4)]`, 표본 판정 끔(ZIP의 "최대는 다 시도" 원칙)
- `SevenZipArchiveWriter(threads=None)`: `threads < 1`이면 ValueError. `threads` 속성으로 실제 스레드 수 노출.
- `_install_parallel_lzma2()`: 첫 파일을 쓰기 직전에 `header.initialize()`로 폴더를 얻고(py7zr이 첫 write에서
  부르는 것과 같은 호출, 두 번째부터는 같은 폴더 반환) `chain[0]`이 `LZMA1Compressor`일 때만 교체한다.
  아니면 한 스레드 경로로 남는다.
- `_BcjThenParallelLzma2`: BCJ는 스트림 위치에 따라 주소를 바꾸는 필터라 블록마다 돌리면 경계에서
  어긋난다. 그래서 BCJ는 스트림 전체에 한 줄로 돌리고 그 출력만 블록으로 자른다. 7z 헤더의 코더 체인은
  py7zr이 filters로부터 쓴 [BCJ, LZMA2] 그대로다.

### 3-3. 상위 계층

- `format_registry.get_writer(threads=None)`: 7z writer일 때만 전달.
- `CompressService.compress(threads=None)`, `compress_each`: 동시 항목이 2개 이상이면 항목당
  `max(1, cpu_count // 동시 항목 수)`.
- CLI `compress --threads N`: 기본 None(자동). 1 미만이면 stderr 안내 + 종료 코드 1(`--volume-size`와 같은 처리).
- 의존성: `psutil>=7,<8` 추가(물리 코어 수·남은 메모리). ctypes가 아키텍처 테스트로 금지되어 있어
  표준 라이브러리만으로는 Windows의 남은 메모리를 알 수 없다.

## 4. 데이터 흐름

파일 읽기(py7zr, 메인) → CRC32(메인) → BCJ(메인, 수백 MB/s) → 블록 버퍼 → 스레드 풀 LZMA2
→ 순서대로 출력 → (암호 시 AES, 메인) → multivolumefile(4000MB 단위로 .001, .002 …).

## 5. 예외 처리

- 블록 압축 중 예외는 `Future.result()`에서 메인 스레드로 다시 올라와 py7zr의 write/close에서 터진다.
- `close()`는 py7zr close가 실패해도 `finally`에서 스레드 풀을 정리한다.
- liblzma 출력이 0x00으로 끝나지 않으면(있을 수 없는 경우) RuntimeError로 즉시 중단 - 깨진 아카이브를 만들지 않는다.

## 6. 테스트 전략

- `tests/infrastructure/test_parallel_lzma2.py`: 여러 블록·조각 크기 조합 왕복, 빈 입력, 스레드 수와 무관한
  동일 출력, 비압축 블록 크기/왕복, 계약(필터 제한, flush 뒤 compress 금지, close), 표본 판정,
  블록·메모리·스레드 계산(psutil 대체).
- `tests/infrastructure/test_sevenzip_adapter.py`: STORE=COPY, 레벨별 [BCJ, LZMA2], 병렬 장착 회귀,
  BCJ가 블록 경계를 넘는 데이터의 다중 블록 왕복(무암호/암호), 분할+제외 조합, bsdtar 목록·해제.
- registry/service/CLI 전달 테스트.

## 7. 개선 포인트

- 파일 경계에 맞춘 블록 분할(작은 파일 많은 폴더에서 블록 경계 손실 감소).
- 압축 안 되는 파일을 별도 COPY 폴더로 담기(py7zr이 폴더 여러 개 쓰기를 지원하면).
- GUI 옵션 창에 스레드 수 선택.
- 7z 해제 쪽 병렬화(블록마다 사전 초기화되어 있어 이론상 가능).
