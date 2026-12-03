[Document Path]
\conductor\tracks\track_20261203_sevenzip_parallel\plan.md

---
트랙ID: track_20261203_sevenzip_parallel
문서경로: \conductor\tracks\track_20261203_sevenzip_parallel\plan.md
프로젝트명: PackNine
작업일시: 2026-12-03
작성자: Kent
문서유형: Plan
세션목적: 7z 압축 속도 개선(멀티코어 LZMA2, 레벨 매핑)
track_status: draft
parent_track: track_20260928_bandizip_superiority
depends_on:
  - track_20260909_split_archive
impact_matrix:
  track_20260909_split_archive: Low
  track_20260928_bandizip_superiority: Medium
---

## 1. 기획 배경

게임 폴더(수 GB~81GB)를 7z로 분할 압축하면 너무 느리다. 실측으로 902MB Unity 게임 폴더
(`MILF Conditioning`, 32개 항목)를 358초에 609MB로 압축했다 - 약 2.5MB/s. 81GB면 9시간이다.

## 2. 문제 정의

- `sevenzip_adapter.SevenZipArchiveWriter`가 py7zr 기본 필터(BCJ + LZMA2 프리셋 7)를 그대로
  쓴다. py7zr은 Python 표준 `lzma`(liblzma)를 한 스레드로 돌리므로 24 논리 코어 PC에서
  코어 하나만 쓴다.
- `--level`(CompressionLevel)이 7z에서는 무시된다. "저장(0)"을 골라도 LZMA2로 압축한다.
- 이미 압축된 데이터(동영상·PNG·OGG·압축 파일)도 같은 비용으로 LZMA2를 돌린다.

## 3. 목표

- 게임 폴더 기준 "보통" 레벨에서 현재 대비 5배 이상 빠르게, 압축률은 지금과 비슷하게.
  결과물은 업로드 대역 0.6MB/s 환경으로 올라가므로 압축률을 크게 버리는 방식은 답이 아니다.
- 레벨을 실제 압축 설정에 매핑한다(0 = 저장).
- ZIP도 같은 문제가 있으면 함께 본다(우선순위는 7z).

## 4. 범위

In:
- 7z 쓰기의 멀티코어 LZMA2, 레벨 매핑, 압축 안 되는 블록 빠른 처리.
- CLI `compress --threads N` 옵션(기본: 물리 코어 수, 메모리에 맞춰 자동 조절).
- "각각 압축"에서 항목별 스레드 몫 나누기.

Out:
- 7z 해제 속도(py7zr 해제는 이번 범위 밖).
- ZIP 단일 아카이브 내부 병렬화(이유는 analysis.md 4-6).
- GUI 옵션 창의 스레드 선택 UI(기본값 자동이라 당장 필요 없음).

## 5. 사용자 시나리오

1. 오너가 `PackNine.exe compress "I:\Games\X" -o X.7z --volume-size 4000`을 실행한다.
   지금처럼 `X.7z.001`, `.002` …가 만들어지되 몇 배 빨리 끝난다.
2. 받는 쪽은 7-Zip·반디집·PackNine·Windows tar로 그대로 푼다.
3. 다른 작업으로 메모리가 빠듯하면 PackNine이 스레드를 알아서 줄인다. 직접 정하고 싶으면
   `--threads 8`을 준다.

## 6. 성공 기준

- 같은 샘플·같은 조건 2회 측정에서 "보통" 레벨 속도 5배 이상.
- 압축률이 0.13.1 대비 같거나 더 좋음(크게 나빠지지 않음).
- bsdtar(`C:\Windows\System32\tar.exe`) 목록·해제, PackNine 왕복 해제가 원본과 바이트 단위로 같음.
- 기존 테스트 전부 통과, 아키텍처 메타 테스트(SECURITY.md 6번) 통과.

## 7. 리스크 및 가정

- 가정: 측정 시점에 다른 PackNine 압축 프로세스 4개가 CPU 4코어 정도와 메모리를 쓰고 있다.
  절대 속도는 머신 상태에 따라 흔들리므로 전후 비교는 같은 조건에서 두 번씩 잰다.
- 리스크: 스레드마다 LZMA2 인코더 메모리(수백 MB)가 들어 16GB PC에서 페이징할 수 있다.
  → 남은 메모리 기준으로 스레드 수를 자동 제한한다.
- 리스크: py7zr에 압축기 주입 공개 API가 없어 내부 구조(Folder.compressor.chain)를 만진다.
  → 구조가 다르면 한 스레드 경로로 조용히 되돌아가고, 회귀 테스트가 잡는다. py7zr은 `<2`로 묶여 있다.
