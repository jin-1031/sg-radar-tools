# PCR 증강 도구

기존 PCR1/1000을 읽고 합성 스트레스 시험용 PCR을 만듭니다. 기존 Radar Studio의 C++ Recorder로 직렬화하고, 기존 Python Reader로 출력의 구조와 시각 매핑을 대조합니다. 일반 Studio의 저장 시각 갱신과 기본 Reader의 표시 동작은 유지합니다.

## 빌드 및 실행

MSVC x64 Developer PowerShell 또는 WSL에서 저장소 루트를 기준으로 실행합니다. Python 3.10 이상이면 `zstandard`를 설치합니다.

```powershell
cmake -S tools/pcr -B pcr-build -DCMAKE_BUILD_TYPE=Release
cmake --build pcr-build --config Release
ctest --test-dir pcr-build -C Release --output-on-failure
python -m pip install "zstandard>=0.22,<1"
$env:PCR_AUGMENT_CORE = (Resolve-Path .\pcr-build\Release\pcr_augment_core.exe).Path
python -B -m unittest discover -s tools/pcr/tests -v
```

Ninja single-config 빌드의 EXE는 `pcr-build/pcr_augment_core.exe`, WSL 바이너리는 `pcr-build/pcr_augment_core`입니다. 환경 변수 대신 서브커맨드 **앞**에 `--core PATH`를 지정할 수 있습니다. Windows Worktree의 `.git`을 WSL이 열 수 없는 경우 Windows `git rev-parse HEAD`로 검증한 전체 SHA를 `--source-sha`로 전달합니다.

```powershell
$source = 'C:\data\raw\take.pcr'
python -B tools/pcr/pcr_augment.py inspect $source
python -B tools/pcr/pcr_augment.py augment $source --output C:\data\run-01 --session 0 --seed 1127 --step point:30 --step frame:5 --dry-run
python -B tools/pcr/pcr_augment.py augment $source --output C:\data\run-01 --session 0 --seed 1127 --step point:30 --step frame:5
python -B tools/pcr/pcr_augment.py verify C:\data\run-01 --input $source
python -B tools/pcr/pcr_augment.py batch C:\data\recipe.json --output C:\data\batch-01
```

`--session`은 내부 **ID**입니다. 지정하면 그 세션만 출력하며, 생략하면 저장 순서대로 전체 세션에 적용합니다. `--dry-run`은 C++ 변형과 구간 검사를 메모리에서 실행하고 쓰지 않습니다. `--copy-bytes`는 변형과 세션 선택이 없는 바이트 복사입니다. `--step` 없는 일반 실행은 기존 헤더와 논리적 payload를 보존하며, zstd 버전이나 압축 설정에 따라 압축 바이트가 달라질 수 있습니다.

배치 명세는 `{"schema_version":1,"cases":[{"name":"take-point30","input":"raw/take.pcr","session":0,"seed":1127,"steps":["point:30"]}]}` 형태입니다. 입력 상대 경로는 레시피 파일 위치 기준입니다. 각 케이스를 별도 번들로 만들고, 실패 사유와 성공 결과를 `batch-result.json`에 저장합니다. 같은 이름을 덮어쓰지 않습니다. 번들은 임시 위치에서 검증한 다음 새 디렉터리로 이동합니다. 원본 raw/processed 디렉터리 아래에는 출력하지 않습니다. PCR의 압축 전후 크기는 각각 512 MiB로 제한하며 내부 구현은 파일·레코드를 메모리에 유지합니다. 큰 배치는 순차 실행합니다.

## 변형 규칙

| 옵션 | 동작 |
| --- | --- |
| `point:30` | 프레임별 점 중 30% 제거. 0~100%, 최대 소수 둘째 자리. 제거 개수는 가까운 정수로 반올림하며 반은 올림 |
| `burst:30:time:2000000:3000000` | 원본 상대 시각 [2초, 3초)에서만 점을 30% 제거. `index`는 원본 0-based 프레임 인덱스 |
| `frame:5` | 남은 내부 프레임 중 5% 선택 제거. 최초·최종 프레임은 보호. 100%는 내부 프레임만 모두 제거 |
| `frame-window:index:8:20` | 지정 구간의 내부 프레임을 제거. 최초·최종 관측 시각과 원본 frameCount 유지 |
| `empty:time:5000000:5500000` | 해당 프레임의 점만 모두 제거. 프레임 레코드와 관측 시각 유지 |
| `time:1.25` | 관측 시각을 유리수로 배율 변환. 0보다 큰 배율을 사용하며 기약분수의 분자·분모는 각각 1,000,000 이하 |

구간은 모두 원본 `[시작, 끝)`이며, 여러 구간과 변형은 지정 순서대로 적용합니다. 범위가 잘못됐거나 해당 구간에 남은 프레임이 없으면 실패합니다. 변형 없는 읽기·쓰기에는 빈 세션을 보존합니다. 배율은 각 단계의 누적 시각을 마이크로초 단위로 반올림한 뒤 차분합니다. 반올림으로 인한 같은 시각은 허용하고 시간 역전·정수 overflow는 거부합니다. 최초 프레임의 저장 `deltaUs`는 보존합니다. 첫 관측 기준의 시각은 0입니다.

C++의 MT19937과 고정 샘플링 규칙을 사용하며, 같은 입력·세션·변형 순서·Seed에서 제거 위치가 재현됩니다. 같은 증강 실행 환경과 zstd 버전에서 출력 해시도 검증할 수 있습니다. 남은 점의 순서, xyz·Doppler·power·target ID는 보존합니다. 별도 Target 배열은 원본 센서 기록으로 유지합니다. 연관 Point가 모두 제거되어도 Target 레코드와 원래 경계값은 남을 수 있습니다. 가상 Target 재판정은 하지 않습니다. TCP의 payload 크기는 기존 Emulator 레이아웃으로 계산하고, 변경 세션의 프레임·세션 길이와 바이트 수 및 남은 북마크 인덱스를 다시 기록합니다.

파일 magic·버전, 센서 설정, 원본 파일 저장 시각, 예약 바이트, 세션 ID·시각·이름·설명·태그는 유지합니다. 헤더의 세션·프레임 개수와 압축 전후 크기는 생성 파일 기준으로 기록합니다. 제거 프레임의 북마크는 함께 제거합니다. 시간 배율은 Doppler를 그대로 두는 **시간 민감도 시험**입니다. 포인트 제거 또한 물리적 레이더 반사나 가림의 재현으로 해석하지 않습니다.

## 자동 평가와 파생 정답

`--parent-manifest`와 `--parent-annotations`에 검토하던 ElevSafe 1단계 자료를 지정할 수 있습니다. 원본의 Source Session ID와 split을 유지하고 cfg·맵 해시를 확인합니다. 자산·데이터 경로는 실행 OS의 절대 경로 또는 manifest의 상대 경로를 사용합니다. 출력에는 다음 파일이 있습니다.

- `augmented/*.pcr`과 `augmentation-metadata.json`은 입출력 해시, 파라미터, Seed, 도구·zstd 버전, 프레임·점·시각 변경을 기록합니다.
- `frame-time-map.csv`는 원본 프레임마다 원본 인덱스·번호·시각과 출력 위치·시각을 기록합니다. 삭제된 행의 출력 칸은 비어 있습니다.
- `dataset-manifest.json`과 `annotations.json`은 ElevSafe 평가기의 Manifest 및 정답 Schema v1을 사용합니다. 원본 PCR 평가에 이 증강 브랜치는 필요하지 않습니다. 새 번들의 데이터 경로와 동봉된 공간 cfg·맵 경로는 manifest 위치 기준이므로 번들 전체를 다른 위치로 옮겨 평가할 수 있습니다. 원본 manifest에서 상속한 외부 cfg·맵은 별도로 준비합니다. 여러 번들을 함께 평가할 때는 공통 데이터 루트와 자산 루트를 정하고 PCR·cfg·맵 및 정답의 참조를 같은 기준으로 맞춥니다.

```text
python -B <elevsafe>/tools/evaluation/evaluation.py validate --manifest <bundle>/dataset-manifest.json --annotations <bundle>/annotations.json --reader <radar>/tools/pcr/pcr_loader.py
python -B <elevsafe>/tools/evaluation/evaluation.py run --manifest <bundle>/dataset-manifest.json --annotations <bundle>/annotations.json --reader <radar>/tools/pcr/pcr_loader.py --runner <Release-runner> --cohort augmented --analysis --output <new-report>
```

파생 라벨의 시간 구간·허용 지연·오차는 같은 관측 시각 매핑으로 옮깁니다. 기존 C Track ID 대응은 복사하지 않습니다. 파생 라벨은 모두 `unreviewed`, `evaluable:false`로 생성합니다. 라벨 의미 보존 후보와 사건 구간에 프레임·비어 있지 않은 점이 남았는지는 별도 기록합니다. 관측 프레임이 남아 있어도 해당 인물의 점이 남았다는 보장은 없습니다. 팀은 정답과 관측 가능성을 검토하고 평가 정책을 고정한 뒤 명세에서 평가 가능 여부를 확정합니다.

## Windows 수동 재생

Radar Emulator를 기존 방식으로 실행하고 폴더 선택에서 해당 케이스의 `augmented` 폴더를 엽니다. 20 FPS와 **Restart from beginning**을 선택합니다. 기존 GUI 컨트롤러의 최초 활성화는 임의 위치에서 시작할 수 있고, 이 설정은 루프 끝에서 0으로 돌아가는 정책입니다. 처음부터의 정확한 자동 비교에는 기존의 시작 인덱스 지정 Headless 도구 또는 오프라인 Runner를 사용합니다. Emulator 창은 최소화하지 않고 기존 Windows Release Backend와 로컬 Chrome Dashboard를 실행합니다. 고정 FPS 재생은 PCR에 기록된 `deltaUs`를 송출 간격으로 사용하지 않습니다.

## 고급 강건성 시험

고급 단계는 `--space-profile <JSON>`을 받습니다. 배치 케이스별로 `space_profile` 경로를 지정할 수도 있습니다. 아래 값은 **탐색용 유효 영역** 예시입니다. PCR 헤더의 표시용 FOV나 샘플에서 관측한 속도를 장치의 검증된 최대 사양으로 간주하지 않습니다.

```json
{
  "schema_version": 1,
  "source": "sample-based exploratory stress envelope",
  "review_status": "exploratory",
  "config": "path/to/elevator_3rd.cfg",
  "sensor": {
    "max_range_m": 5.5,
    "hfov_deg": 90,
    "vfov_deg": 90,
    "doppler_min_mps": -2.5,
    "doppler_max_mps": 2.5
  }
}
```

| 명령 예시 | 효과 |
| --- | --- |
| `--step xyz:.01:.03:.05` | 센서 좌표에서 축별 독립 균등 교란, 단위 m, 값은 `±` 최대값 |
| `--step doppler:.1` | 원래 부호가 있는 시선 속도에 균등 교란, 단위 m/s |
| `--step outliers:10:-.4:.4:3:3.7:-.5:.2:10958:0:.05` | 현재 점 수의 10%, XYZ 박스, raw power, Doppler, 기존·삽입 점과의 최소 거리 |
| `--step background:5` | 검토된 같은 설치의 빈 장면 PCR에서 점을 샘플링. `--background-donor <JSON>` 필요 |
| `--step space-drop:50:common:-.6:.6:.45:1.35:.1:2` | 공통 XYZ 박스에 들어오는 점의 50% 제거. 센서 좌표는 `common` 대신 `sensor` |

고급 단계에 `:time:2000000:3000000` 또는 `:index:8:20`을 붙여 반개구간을 지정할 수 있습니다. 시각·인덱스는 원본 기준이고 공간 조건은 해당 단계까지 변형된 좌표를 검사합니다. 축별 경계는 `[min,max)`입니다. 허용 범위를 벗어난 노이즈 제안은 원래 Point를 유지하고 집계합니다. 고립 이상점은 지정 영역과 간격을 만족시키는 후보만 삽입하며, 유효 위치를 확보할 수 없으면 해당 케이스가 실패합니다. 0 강도에서는 원래 값이 유지됩니다. 새 Point의 target ID는 제품에서 사용 중인 미할당 값 `-1`이며 별도 Target 배열과 경계값은 원본 기록으로 남습니다.

지원 영역의 센서 축은 앞쪽 +Y, 오른쪽 +X, 위쪽 +Z입니다. 이 도구는 +Y, 거리, 수평 및 수직 각도와 속도 경계를 확인합니다. 공식 cfg의 pose를 사용해 공통 좌표로 `Rz(yaw) Ry(pitch) Rx(roll) * p + t`를 계산합니다. 원점은 문턱 중앙 바닥이며 +Y는 캐빈 안쪽입니다. 역변환은 `Rᵀ(p - t)`입니다. B의 float 연산과 더블 계산의 경계 차이가 있으므로, 정확히 ROI 경계에 놓인 점을 의미 있는 물리 판정 근거로 사용하기 전 수치 허용 오차를 확인하세요.

배경점의 출처 JSON은 `schema_version: 1`, `pcr`, `pcr_sha256`, `config_sha256`, `review_status: "reviewed"`, `empty_scene: true`, `source`를 포함합니다. 입력의 부모 manifest와 공간 cfg에 일치해야 합니다. 추가점에는 donor의 원본 flat point 인덱스가 남습니다. 위치 교란과 배경 재표본화가 실제 전자기 반사·다중 경로·가림을 재현하지는 않습니다.

`augmentation-metadata.json`에 검토 상태, 공간 cfg·맵 출처와 해시, 단계별 시도·제안 거부·변경·삽입·삭제, 실제 변위의 평균·RMS·최대를 기록합니다. `point-lineage.csv.gz`는 프레임마다 가변 길이의 목록으로, 출력 Point 순서대로 `-1:원본점인덱스` 또는 `삽입단계:점인덱스`가 들어 있습니다. 새로 넣은 점만 남은 프레임은 원본 관측 포인트가 없는 상태로 기록할 수 있도록 전체 원본 잔존 수와 삽입 잔존 수를 구분합니다. PCR·프레임 매핑과 이 파일들의 해시는 `verify`에서 확인합니다.

### 승객 마스크와 환경 변경 검토

```text
python -B tools/pcr/spatial_profile.py profile.json
python -B tools/pcr/spatial_profile.py profile.json --proposed-profile other-profile.json
python -B tools/pcr/spatial_profile.py profile.json --pcr take.pcr --mask reviewed-mask.json --dx .1 --dy 0
python -B tools/pcr/stress_report.py EXISTING_EVALUATION_RUN --output NEW_STRESS_REPORT
```

마스크에는 버전·PCR SHA256·세션 ID·검토자·독립 출처·person ID와 순차적으로 이어진 원본 프레임별 Point 인덱스가 필요합니다. cfg의 ROI와 별도로, 프로필의 `physical_cabin`에는 검토된 `box_m`과 `source`, `review_status: "reviewed"`를 둡니다. 승객 이동 검사는 원래 점과 목표점·이동 구간의 벽 및 영역 조건, 역변환 후 센서 영역을 확인하는 미리보기입니다. 미리보기가 통과해도 새 PCR이나 사람 라벨을 쓰지 않습니다.

센서 target ID와 B의 프레임별 cluster ID는 사람별 원본 마스크로 승격하지 않습니다. B의 필터 후 점에는 제거된 원본 인덱스가 없습니다. 실제 공간 변경은 새 PCR·cfg·배경 맵·정답을 함께 버전 관리하고, 기존 B의 센서 polar-bin 배경 맵을 재검토합니다. 센서 또는 구조가 달라지는 경우 실측 빈 장면과 기존 `build_background` 이용을 우선 검토합니다.

`stress_report.py`는 기존 1단계의 평가 결과를 원본·변형 순서와 강도·Seed별로 묶습니다. 관측 FALL/IMMOBILE과 원본 대비 전이 차이를 보여주며 평가기 상태와 정답을 수정하지 않습니다.

## 검토된 공간 변형과 ROI 민감도

기존 `spatial_profile.py`의 미리보기는 유지합니다. 실제 공간 증강은 `pcr_augment.py augment`에서 명시적으로 요청합니다. `--dry-run`은 검토 조건, B 설정 로드, PCR Core 적용 가능성을 검사하고 결과 디렉터리를 발행하지 않습니다.

```text
python -B tools/pcr/pcr_augment.py --core <pcr_augment_core> augment <input.pcr> --output <new-bundle> --session 4 --space-profile <source.json> --spatial-plan <plan.json> --config-runner <pcr_evaluation_runner> --step geometry --dry-run
python -B tools/pcr/pcr_augment.py --core <pcr_augment_core> augment <input.pcr> --output <new-bundle> --space-profile <source.json> --roi-overrides <roi.json> --config-runner <pcr_evaluation_runner>
python -B tools/pcr/pcr_augment.py --core <pcr_augment_core> verify <new-bundle> --input <input.pcr>
```

첫 명령에서 `--dry-run`을 빼면 검증된 파일을 생성합니다. `--spatial-plan`은 정확한 PCR SHA256, 명시적인 내부 세션 ID, `schema_version: 1`, `kind: "passenger"`, `groups`를 받습니다. 그룹마다 고유 `id`, `role: "person"`, `method`, `source`, `reviewer`, `review_status: "reviewed"`, `independent_review: true`, 원본 첫 관측 기준 `reviewed_time_us: [시작, 끝]`(양끝 포함), `frames`의 원본 `frame_index`와 `point_indices`를 지정합니다. 연속된 원본 프레임만 마스크로 받을 수 있습니다. 후보를 제품 검출 결과에서 만들었으면 별도의 독립 검토를 거친 뒤 사용하세요.

그룹의 `operation`에는 다음 중 하나를 지정합니다.

| 변환 | 예시 |
| --- | --- |
| 수평 이동 | `{"type":"translate","offset_m":[0.15,0.04]}` |
| 고정 중심 수평 회전 | `{"type":"rotate","angle_deg":90,"center":{"mode":"fixed","xy_m":[0,2]}}` |
| 검토된 사람 중심 회전 | `center.mode: "trajectory"`, 리뷰 출처·검토자·상태, 원본 프레임 번호 문자열 → `[x,y]`의 `frames_xy_m` |
| 좌우 반전 | `{"type":"mirror","axis_x_m":0}` |

공통 좌표의 수평 강체 변환을 적용하며 높이와 사람 내부 거리를 부동소수점 정밀도 내에서 보존합니다. 프로필에는 cfg, 센서 범위, 검토된 `physical_cabin`과 `navigation`이 필요합니다. `navigation`에 출처, 검토자, `review_status: "reviewed"`, `allowed_boxes_m`, 선택적 `blocked_boxes_m`을 지정합니다. 승강장과 문 통과가 합법적이라면 두 위치와 통과 구간을 허용 볼륨으로 명시합니다. B ROI는 관측 검토 정보로 기록합니다. 실제 벽의 근거는 검토된 공간 명세입니다. 같은 환경의 변환은 점의 이동 경로와 프레임 간 마스크 중심 경로를 보수적으로 검사합니다. 좌우 반전의 경로 검사는 좌우 위치 사이의 직선을 검토합니다. 여러 사람의 결과 AABB가 겹치면 거부합니다. 이 검사는 사람 간 동적 충돌이나 점별 프레임 간 대응을 입증하지 않습니다.

동일 프로필의 승객 변환은 마스크 밖 Point를 그대로 보존합니다. 복합 실행에서는 `geometry`를 순서대로 한 번 배치하며, 앞서 삭제된 점은 원본 계보로 구분합니다. 삽입점은 원본 마스크에 포함되지 않습니다. 검토한 XYZ 경로를 유지하기 위해 XYZ 노이즈와 geometry 조합은 거부합니다. 원래 power, signed Doppler, target ID, Target 배열과 PCR 센서 헤더를 기록값으로 보존합니다. 이동한 Point에 대한 Target 위치와 방사속도를 기하학적으로 보정하지 않습니다.

ROI 민감도는 `{"door.x_min":-0.50}`처럼 기존 B의 `cabin`, `door`, `hall` 박스 경계만 변경합니다. PCR은 바이트 단위로 복제하며 pose와 polar bin 설정을 유지하므로 같은 맵을 번들에 복사합니다. C의 자체 문턱·안전 임계값은 이 경로에서 변경할 수 없습니다.

합성 환경은 두 프로필에 `synthetic_fixture: true`를 명시하고, 공간 계획을 `kind: "synthetic_environment"`, `synthetic_input: true` 및 검토 정보로 작성합니다. 원본 세션의 모든 점을 `person`, `structure`, `static_background`로 분류합니다. 구조점만 목표 캐빈의 폭·깊이에 맞추어 바꾸고, 사람에는 독립적으로 지정한 강체 변환을 적용합니다. 문 ROI·통과 경계는 목표 cfg와 명세에서 제공하며 문짝 위치를 원본 점에서 자동 추론하지 않습니다. 새 센서 pose로 원래 관측점의 좌표를 재투영하고, 변환 단계에 남은 점이 새 센서 범위 밖이면 실패합니다. 원래 보이지 않은 점은 추가하지 않습니다.

합성 환경에서는 `--target-profile <target.json> --background-builder <build_background>`가 필요합니다. 대상 프로필의 `background_review`에 검토 정보, `empty_scene: true`, `method: "build_background"`, 상대 `empty_csv`, `empty_csv_sha256`, `cfg_sha256`, `map_sha256`를 지정합니다. 기존 B 도구로 빈 장면의 맵을 다시 구축하여 검토한 목표 맵과 대조합니다. 센서 이동과 구조 변경은 합성 기능 검증 범위입니다. 실제 센서 위치를 바꿨을 때의 가려짐, 반사와 새 시야 관측을 재현하려면 별도의 실측이 필요합니다.

출력의 `environment/`에는 유효성 검증을 거친 cfg·맵과 공간 검토 자료가 있습니다. 파생 정답은 미검토이고, 원본 FALL/IMMOBILE 시간은 검토 참고 자료에만 남습니다. 변형된 마스크 중심·B ROI·시간 매핑을 보고 원본 좌표, 승하차, 문턱 점유와 제어 기대값을 독립적으로 재검토해야 합니다. 동일 PCR을 여러 ROI cfg로 평가할 때 최신 평가기는 cfg·맵 해시가 다른 사례를 별도로 집계합니다.

합성 테스트는 `tests/test_pcr_spatial.py`에서 작은 PCR과 마스크를 만들며 개인정보나 실제 촬영 파일을 사용하지 않습니다. `PCR_AUGMENT_CORE`, `PCR_CONFIG_RUNNER`, `PCR_BACKGROUND_BUILDER`에 각 빌드의 실제 경로를 주면 로드·맵 재생성 시험도 실행됩니다. Background Builder는 ElevSafe의 `signal_processing`을 별도 소스로 CMake Configure 후 `build_background` 타깃을 빌드합니다.
