#!/usr/bin/env python3
"""트렌드림 유튜브 업로드 인증(한 번만, 다시 인증할 때도 이걸로).

구글 클라우드에서 받은 OAuth 클라이언트 파일(client_secret_*.json)로 로그인 허용을 받아
깃헙 시크릿 YT_CLIENT_ID · YT_CLIENT_SECRET · YT_REFRESH_TOKEN 에 바로 넣는다. 값은 화면에 찍지 않는다.

  python3 reel/mac/yt_auth.py ~/Downloads/client_secret_XXXX.json

로그인 주소는 클립보드에 복사된다. 반드시 '트렌드림' 크롬 프로필 창에 붙여 넣을 것(회사 계정 창이면
Personal mode 앱이라 client_user_mismatch 로 거절된다).
"""
import base64, hashlib, http.server, json, os, secrets, shutil, subprocess, sys, threading, urllib.parse, urllib.request
from pathlib import Path

REPO = "Leche/trend-articles"
SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
KEEP = Path.home() / ".config/trenddream/yt-client.json"


def main():
    src = Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else KEEP
    raw = json.loads(src.read_text())
    c = raw.get("installed") or raw.get("web")
    cid, csec = c["client_id"], c["client_secret"]

    got = {}
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in q or "error" in q:
                got.update({k: v[0] for k, v in q.items()})
                msg = "허용 완료. 이 창은 닫아도 돼요." if "code" in q else f"거절됨: {q.get('error', [''])[0]}"
            else:
                msg = "대기 중"
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write(f"<h2 style='font-family:sans-serif'>{msg}</h2>".encode())
        def log_message(self, *a): pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_address[1]}/"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": SCOPES,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    subprocess.run(["pbcopy"], input=url.encode())
    print("로그인 주소를 클립보드에 복사했어요. '트렌드림' 크롬 프로필 창 주소창에 붙여 넣고 허용을 눌러 주세요.")
    print("(5분 안에 허용하지 않으면 끝나요)")

    import time
    for _ in range(300):
        if got: break
        time.sleep(1)
    srv.shutdown()
    if "code" not in got:
        sys.exit(f"허용을 받지 못했어요: {got.get('error', '시간 초과')}")
    if got.get("state") != state:
        sys.exit("state 불일치 — 다른 요청이 섞였어요. 다시 실행해 주세요.")

    tok = json.load(urllib.request.urlopen(urllib.request.Request(
        "https://oauth2.googleapis.com/token", method="POST",
        data=urllib.parse.urlencode({"code": got["code"], "client_id": cid, "client_secret": csec,
                                     "redirect_uri": redirect, "grant_type": "authorization_code",
                                     "code_verifier": verifier}).encode()), timeout=20))
    if not tok.get("refresh_token"):
        sys.exit("refresh_token 이 안 왔어요. 구글 계정 > 보안 > 서드파티 연결에서 이 앱을 지우고 다시 실행해 주세요.")

    ch = json.load(urllib.request.urlopen(urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
        headers={"Authorization": f"Bearer {tok['access_token']}"}), timeout=20))
    items = ch.get("items") or []
    if not items:
        sys.exit("이 계정에 유튜브 채널이 없어요. 채널을 만든 계정으로 허용했는지 확인해 주세요.")
    print(f"연결된 채널: {items[0]['snippet']['title']} ({items[0]['id']})")

    env = dict(os.environ, GH_HOST="github.com")
    for name, val in (("YT_CLIENT_ID", cid), ("YT_CLIENT_SECRET", csec), ("YT_REFRESH_TOKEN", tok["refresh_token"])):
        subprocess.run(["gh", "secret", "set", name, "-R", REPO], input=val.encode(), env=env, check=True,
                       stdout=subprocess.DEVNULL)
        print(f"깃헙 시크릿 {name} 저장")

    if src != KEEP:                                   # 다시 인증할 때 쓰려고 클라이언트 파일을 잠가 보관
        KEEP.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), KEEP); KEEP.chmod(0o600)
        print(f"클라이언트 파일을 {KEEP} 로 옮겨 잠가 뒀어요.")


if __name__ == "__main__":
    main()
