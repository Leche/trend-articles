"""요약 영상이 '지금 다이제스트 그대로' 만들어졌는지 가리는 지문 (2026-12-06).

예전엔 기사 제목 목록만 해시해서, 영상을 만든 뒤 인트로 · 헤드라인 · so-what · 썸네일만 고치면
"같은 영상이 이미 있다"로 보고 다시 만들지 않았다. 영상 대본과 화면은 agit-digest-data 전체와
썸네일 파일을 쓰므로 둘 다 지문에 넣는다. 썸네일은 교체해도 파일 이름(thumb-N.ext)이 그대로라
내용(git blob sha)으로 본다 — 로컬 파일이든 GitHub contents API 의 sha 든 같은 값이 나온다.

기록 파일의 키 이름은 호환을 위해 그대로 titles_hash 를 쓴다.
쓰는 곳: reel/build.py(기록) · reel.yml(정기 실행 건너뛰기) · agit-post.yml(발행 때 영상 고르기) · reel/mac/reel_upload.py
"""
import hashlib
import json
import os
import re

_DG_RE = re.compile(r'<script id="agit-digest-data" type="application/json">(.*?)</script>', re.S)


def blob_sha(data):
    """git 이 파일에 매기는 blob sha — GitHub contents API 의 sha 와 같다."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def digest_hash(html, thumb_sha):
    """html: 다이제스트 index.html 본문. thumb_sha: 썸네일 파일 이름 → blob sha(없으면 None)."""
    dg = json.loads(_DG_RE.search(html).group(1))
    thumbs = {a["thumb"]: thumb_sha(a["thumb"]) for a in dg.get("articles", []) if a.get("thumb")}
    payload = json.dumps({"digest": dg, "thumbs": thumbs}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(payload.encode()).hexdigest()[:12]


def local_hash(date, root="."):
    """체크아웃된 레포의 {date}/ 로 지문 계산."""
    base = os.path.join(root, date)
    with open(os.path.join(base, "index.html"), encoding="utf-8") as f:
        html = f.read()

    def sha(name):
        try:
            with open(os.path.join(base, name), "rb") as f:
                return blob_sha(f.read())
        except OSError:
            return None

    return digest_hash(html, sha)
