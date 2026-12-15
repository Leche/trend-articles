#!/usr/bin/env bash
# 봇이 오늘 다이제스트를 고쳐 push 했으면 요약 영상(reel.yml)을 직접 띄운다 (2026-12-15).
#
# 봇(GITHUB_TOKEN)이 push 한 커밋은 깃헙 규칙상 reel.yml 의 push 트리거를 띄우지 못한다.
# 12/15 아침 08:52 기사 교체(리체 push → 영상 생성 시작) 1분 뒤 봇이 인트로를 다시 썼는데
# 영상이 다시 만들어지지 않아, 옛 인트로로 만든 영상을 발행 잡이 거르고 11시까지 기다렸다.
# (그동안은 교체를 전날 밤에 해서 07:00 정기 생성이 최종본을 만들어 드러나지 않았다.)
#
# 날짜를 넘기지 않고 띄우므로 reel.yml 가드가 그대로 판단한다:
# 오늘 실제 발행 예약이 없거나, 같은 지문의 영상이 이미 있으면 건너뛴다.
# 앞서 돌던 영상 생성은 reel.yml 의 concurrency(cancel-in-progress)가 취소하고 최신본으로 다시 만든다.
# 필요: GH_TOKEN, 워크플로 권한 actions: write. 실패해도 잡을 실패로 만들지 않는다.
set -u
today=$(TZ=Asia/Seoul date +%F)
if git diff --name-only HEAD~1 HEAD | grep -qE "^${today}/(index\.html|thumb-)"; then
  echo "[reel-kick] 오늘(${today}) 다이제스트가 바뀌어 요약 영상 생성을 띄움"
  gh workflow run reel.yml --ref main \
    || echo "::warning::[reel-kick] 영상 생성 띄우기 실패 — 트리거 페이지 「요약 영상 지금 만들기」로 대신 눌러 주세요"
else
  echo "[reel-kick] 오늘(${today}) 다이제스트 변경 없음 — 건너뜀"
fi
exit 0
