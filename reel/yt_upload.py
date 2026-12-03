#!/usr/bin/env python3
"""요약 영상을 트렌드림 유튜브 채널에 '일부 공개'로 올리고, 주소를 reel/ready/<날짜>-youtube.json 에 기록한다.

깃헙 액션(reel.yml · reel-youtube.yml)에서 돈다. 맥·VPN·아지트 로그인이 필요 없다(2026-12-03 전환).
아지트는 줄 맨 앞의 유튜브 주소를 본문 플레이어로 바꾸고, 웹훅 글에서도 웹·앱 모두 재생된다(12/3 확인).

  python3 reel/yt_upload.py --date 2026-12-04 --mp4 out/reel.mp4 --meta out/meta.json [--run-id N]

환경 변수: YT_CLIENT_ID · YT_CLIENT_SECRET · YT_REFRESH_TOKEN(맥 reel/mac/yt_auth.py 로 넣음), GH_TOKEN, GITHUB_REPOSITORY.
"""
import argparse, base64, datetime, json, os, re, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path

KST = datetime.timezone(datetime.timedelta(hours=9))


def http(url, data=None, headers=None, method=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def access_token():
    st, _, body = http("https://oauth2.googleapis.com/token", urllib.parse.urlencode({
        "client_id": os.environ["YT_CLIENT_ID"], "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"], "grant_type": "refresh_token"}).encode())
    if st != 200:
        # invalid_grant = 리프레시 토큰이 죽음(6개월 미사용·권한 철회·계정 비밀번호 변경). 맥에서 yt_auth.py 다시 실행.
        sys.exit(f"구글 토큰 갱신 실패 {st}: {body[:200]!r} — 맥에서 python3 reel/mac/yt_auth.py 로 다시 인증")
    return json.loads(body)["access_token"]


def digest(date):
    html = Path(f"{date}/index.html").read_text(encoding="utf-8")
    return json.loads(re.search(r'<script id="agit-digest-data" type="application/json">(.*?)</script>', html, re.S).group(1))


def describe(date, dg):
    d = datetime.date.fromisoformat(date)
    lead = (dg["articles"][0].get("headline") or dg["articles"][0].get("title") or "").strip()
    title = re.sub(r"[<>]", "", f"트렌드림 {d.month}월 {d.day}일 | {lead}")
    if len(title) > 100:
        title = title[:99] + "…"
    lines = [f"{d.year}. {d.month:02d}. {d.day:02d} 트렌드림 다이제스트 요약 영상",
             f"https://leche.github.io/trend-articles/{date}/", ""]
    lines += [f"{a.get('num')}. {re.sub(r'[<>]', '', (a.get('title') or '').strip())}" for a in dg["articles"]]
    return title, "\n".join(lines)


def upload(tok, mp4, title, desc):
    meta = {"snippet": {"title": title, "description": desc, "categoryId": "28",
                        "defaultLanguage": "ko", "defaultAudioLanguage": "ko"},
            "status": {"privacyStatus": "unlisted", "embeddable": True, "selfDeclaredMadeForKids": False}}
    size = mp4.stat().st_size
    st, hd, body = http("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                        json.dumps(meta).encode(), {"Authorization": f"Bearer {tok}",
                                                    "Content-Type": "application/json; charset=UTF-8",
                                                    "X-Upload-Content-Type": "video/mp4",
                                                    "X-Upload-Content-Length": str(size)}, "POST")
    loc = {k.lower(): v for k, v in hd.items()}.get("location")
    if st != 200 or not loc:
        sys.exit(f"업로드 세션 시작 실패 {st}: {body[:300]!r}")
    st, _, body = http(loc, mp4.read_bytes(), {"Authorization": f"Bearer {tok}", "Content-Type": "video/mp4"}, "PUT", timeout=600)
    if st not in (200, 201):
        sys.exit(f"업로드 실패 {st}: {body[:300]!r}")
    return json.loads(body)


def record(date, rec):
    """reel/ready/<날짜>-youtube.json 을 main 에 쓴다(맥 업로더 기록과 같은 방식, 깃헙 API)."""
    repo, path = os.environ["GITHUB_REPOSITORY"], f"reel/ready/{date}-youtube.json"
    h = {"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"}
    st, _, body = http(f"https://api.github.com/repos/{repo}/contents/{path}?ref=main", headers=h)
    sha = json.loads(body)["sha"] if st == 200 else None
    payload = {"message": f"🎬 {date} 요약 영상 유튜브 기록", "branch": "main",
               "content": base64.b64encode(json.dumps(rec, ensure_ascii=False, indent=1).encode()).decode()}
    if sha:
        payload["sha"] = sha
    st, _, body = http(f"https://api.github.com/repos/{repo}/contents/{path}", json.dumps(payload).encode(),
                       {**h, "Content-Type": "application/json"}, "PUT")
    if st not in (200, 201):
        sys.exit(f"기록 실패 {st}: {body[:300]!r}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True); ap.add_argument("--mp4", required=True)
    ap.add_argument("--meta", required=True); ap.add_argument("--run-id", default="")
    a = ap.parse_args()
    meta = json.loads(Path(a.meta).read_text())
    if meta.get("date") != a.date:
        sys.exit(f"영상 날짜({meta.get('date')})와 대상 날짜({a.date})가 다름")
    title, desc = describe(a.date, digest(a.date))
    tok = access_token()
    v = upload(tok, Path(a.mp4), title, desc)
    vid, privacy = v["id"], v.get("status", {}).get("privacyStatus")
    url = f"https://www.youtube.com/watch?v={vid}"
    print(f"[yt] 업로드 완료 {url} (공개 범위 {privacy})")
    if privacy != "unlisted":
        # 2026-11-02 전에는 미인증 프로젝트 업로드가 비공개로 잠겼다. 다시 잠기면 아지트에서 재생이 안 되니 기록하지 않는다.
        sys.exit(f"공개 범위가 unlisted 가 아님({privacy}) — 기록하지 않음. 유튜브 스튜디오에서 확인 필요")
    record(a.date, {"date": a.date, "video_id": vid, "url": url, "titles_hash": meta.get("titles_hash"),
                    "duration": meta.get("duration"), "run_id": a.run_id,
                    "uploaded_at": datetime.datetime.now(KST).isoformat(timespec="seconds")})
    print(f"[yt] reel/ready/{a.date}-youtube.json 기록")
    if os.environ.get("GITHUB_OUTPUT"):
        open(os.environ["GITHUB_OUTPUT"], "a").write(f"url={url}\n")


if __name__ == "__main__":
    main()
