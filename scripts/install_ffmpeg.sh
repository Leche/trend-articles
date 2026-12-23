#!/usr/bin/env bash
# 러너에 ffmpeg 를 깐다. 한 번에 90초까지만 기다리고, 멈추거나 실패하면 끊고 다시 시도한다(최대 3번).
# 2026-12-23 22:00 큐레이션이 apt-get 에서 19분 넘게 멈춰 잡 제한 시간(25분)에 잘렸다. 평소엔 10초 안쪽.
# 끝내 못 깔면 exit 1 — 넘어갈지 멈출지는 부르는 워크플로가 정한다.
# apt 출력은 숨기지 않는다. 또 멈추면 어디서 멈췄는지 로그에 남아야 한다.
set -u
LIMIT="${FFMPEG_TRY_SECONDS:-90}"
TRIES=3

if command -v ffmpeg; then exit 0; fi

for i in $(seq 1 "$TRIES"); do
  echo "ffmpeg 설치 ${i}/${TRIES} (제한 ${LIMIT}초)"
  # timeout 을 sudo 안쪽에 둬야 root 로 도는 apt 와 그 자식(내려받기 프로세스)까지 같이 끊긴다.
  sudo timeout -k 10 "$LIMIT" env DEBIAN_FRONTEND=noninteractive bash -c '
    O="-o Acquire::Retries=2 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 -o DPkg::Lock::Timeout=30"
    apt-get $O update -q && apt-get $O install -y -q --no-install-recommends ffmpeg'
  rc=$?
  if [ "$rc" -eq 0 ] && command -v ffmpeg; then exit 0; fi
  echo "ffmpeg 설치 ${i}번째 실패 (exit ${rc}, 124·137 이면 시간 초과)"
  # 설치 도중에 끊겼으면 dpkg 상태를 정리해야 다음 시도가 돈다.
  sudo timeout -k 10 60 env DEBIAN_FRONTEND=noninteractive dpkg --configure -a || true
  if [ "$i" -lt "$TRIES" ]; then sleep 5; fi
done
exit 1
