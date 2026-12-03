[Document Path]
\conductor\tracks\track_20261203_sevenzip_parallel\review.md

---
트랙ID: track_20261203_sevenzip_parallel
문서경로: \conductor\tracks\track_20261203_sevenzip_parallel\review.md
프로젝트명: PackNine
작업일시: 2026-12-04
작성자: Kent
문서유형: Review
세션목적: 7z 병렬 압축 구현 결과 점검
track_status: draft
parent_track: track_20260928_bandizip_superiority
depends_on:
  - track_20261203_sevenzip_parallel (implementation.md)
impact_matrix:
  track_20260909_split_archive: Low
---

## 1. 구현 결과 요약

같은 조건(다른 PackNine 압축 4개 동작 중) 2회 측정, "보통" 레벨 기본 설정:

| 샘플 | 0.13.1 | 새 버전 | 배수 | 압축률 (전 → 후) |
|---|---|---|---|---|
| MILF Conditioning 903MB | 1.9MB/s (480s) | 12.1~12.3MB/s (73~75s) | 6.4x | 0.674 → 0.614 (9% 작아짐) |
| Koromogawari 2.86GB | 3.3MB/s (864s) | 20.8~21.7MB/s (132~137s) | 6.3~6.6x | 0.715 → 0.726 (+1.5%) |

- 호환성: exe로 `compress ... --volume-size 200` → `milf.7z.001~003`. PackNine exe 해제와 bsdtar 3.8.9
  (`C:\Windows\System32\tar.exe`, 볼륨을 이어 붙여) 해제 모두 원본과 동일(`diff -r`). Koromogawari는 PackNine
  해제 동일, bsdtar는 83개 중 일본어 이름 1개를 콘솔 코드페이지로 못 바꿔 건너뜀 - 0.13.1 아카이브도 똑같이
  건너뛰므로 이번 변경과 무관(bsdtar의 이름 변환 한계).
- 테스트: 542 passed, 1 skipped(기존 skip).

## 2. 설계 대비 차이

- 기본 스레드 메모리 예산: 설계는 "남은 메모리 x 1/2"였으나 측정 PC에서 3~4스레드밖에 못 띄워
  `max(남은 x 3/4, 전체 x 1/4)`로 바꿨다(analysis 4-7).
- 비압축 판정: zlib 표본만으로는 리소스 팩의 먼 거리 중복을 놓쳐 Koromogawari 압축률이 25% 나빠졌다.
  기준점 중복 검사를 더했다(analysis 4-3).

## 3. 잘된 점

- 7z 컨테이너·분할·암호는 py7zr/multivolumefile 그대로라 형식 위험이 작다. 우리가 만드는 바이트는 없다
  (liblzma 출력의 끝 표시 1바이트를 떼고 붙이는 것뿐).
- 스레드 수와 무관하게 출력이 같아 재현성이 있다.
- 사전을 키워 블록 손실을 메운 덕에 MILF는 오히려 더 작아졌다.
- 측정이 결정을 두 번 뒤집었다(메모리 예산, 비압축 판정). 첫 구현을 그대로 냈으면 오너 PC에서
  3배, 리소스 팩에서 25% 손해였다.

## 4. 아쉬운 점

- py7zr 내부(`Folder.compressor.chain`)를 만진다. py7zr 2.x에서 깨질 수 있다(조용히 한 스레드로 돌아감).
- 스레드당 메모리가 크다("보통" 약 340MB, 실측 11스레드 최대 작업 집합 약 4GB). 오너처럼 여러 압축을
  동시에 돌리면 각자 예산을 잡으므로 페이징 위험이 커진다.
- 903MB급 폴더는 블록 14개라 코어를 다 못 쓴다.
- 7z 해제는 여전히 py7zr 한 스레드(2.8GB 해제에 약 10분).

## 5. 기술 부채 후보

- 파일 경계 정렬 블록, 압축 불가 파일 별도 COPY 폴더(py7zr 다중 폴더 쓰기 필요).
- 여러 PackNine 프로세스 간 스레드·메모리 조율(지금은 프로세스마다 독립).
- psutil 의존성 추가 - pip-audit 대상에 포함됨.

## 6. 후속 작업

- GUI 압축 옵션 창에 스레드 수(자동/수동) 노출.
- 7z 해제 병렬화(블록마다 사전 초기화된 스트림이라 블록 단위 병렬 해제 가능성 검토).
- ZIP: 단일 아카이브 내부 병렬화는 6번 원칙과 충돌 - 큰 폴더는 7z 사용 권장으로 안내.
