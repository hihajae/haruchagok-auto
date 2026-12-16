"""하루차곡 인스타 자동 게시 프로그램

GitHub Actions가 매일 밤 이 파일을 실행해요.
- schedule.json 에서 "올릴 시간이 지났고 아직 안 올린" 게시물을 찾아
- 인스타그램 API(Instagram 로그인 방식)로 올리고
- 첫 댓글을 단 뒤, posted.json 에 기록해요.

필요한 비밀값(GitHub Secrets): IG_TOKEN  ← 코드에는 절대 적지 않아요.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VER = os.environ.get("IG_API_VERSION", "v23.0")
API = "https://graph.instagram.com/" + VER
FB_API = "https://graph.facebook.com/" + VER
# 인스타 계정 번호 (비밀 아님. 메타 앱 화면에 보이는 숫자)
IG_USER_ID = os.environ.get("IG_USER_ID", "17841475915962515")
KST = dt.timezone(dt.timedelta(hours=9))
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "1"))  # 밀린 게시물이 한꺼번에 올라가지 않게 1개씩


class ApiError(Exception):
    pass


def call(method, path, token, **params):
    params["access_token"] = token
    data = urllib.parse.urlencode(params).encode()
    url = f"{API}/{path}"
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode())
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise ApiError(f"{e.code} {body.replace(token, '***')}") from None


def connect(token):
    """토큰 종류에 맞는 주소를 골라 (계정번호, 아이디) 를 돌려줘요.
    - 인스타 로그인 토큰 → graph.instagram.com
    - 비즈니스 포트폴리오(시스템 사용자) 토큰 → graph.facebook.com"""
    global API
    try:
        me = call("GET", "me", token, fields="user_id,username")
        return me.get("user_id") or me["id"], me.get("username")
    except ApiError as e1:
        API = FB_API
        try:
            me = call("GET", IG_USER_ID, token, fields="id,username")
            return me["id"], me.get("username")
        except ApiError as e2:
            raise ApiError(f"인스타 방식: {str(e1)[:150]} / 페이스북 방식: {str(e2)[:150]}") from None


def create(token, uid, params, optional=()):
    """컨테이너 생성. optional 파라미터가 거절되면 빼고 한 번 더 시도."""
    try:
        return call("POST", f"{uid}/media", token, **params)["id"]
    except ApiError as e:
        dropped = [k for k in optional if k in params]
        if not dropped:
            raise
        print(f"  ↪ {dropped} 없이 다시 시도 ({str(e)[:120]})")
        for k in dropped:
            params.pop(k)
        return call("POST", f"{uid}/media", token, **params)["id"]


def wait_ready(token, cid, limit=900):  # 릴스 영상은 처리에 몇 분 걸릴 수 있어요
    t0 = time.time()
    while time.time() - t0 < limit:
        st = call("GET", cid, token, fields="status_code,status").get("status_code")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise ApiError(f"컨테이너 {cid} 상태 {st}")
        time.sleep(5)
    raise ApiError(f"컨테이너 {cid} 준비 시간 초과")


def publish_post(token, uid, p, base):
    url = lambda path: base.rstrip("/") + "/" + path
    if p["kind"] == "feed" and len(p["images"]) == 1:
        cid = create(token, uid, {"image_url": url(p["images"][0]), "caption": p["caption"], "alt_text": p["alt_text"]}, optional=("alt_text",))
    elif p["kind"] == "feed":
        kids = []
        for img in p["images"][:10]:  # 캐러셀은 최대 10장
            kids.append(create(token, uid, {"image_url": url(img), "is_carousel_item": "true", "alt_text": p["alt_text"]}, optional=("alt_text",)))
        for k in kids:
            wait_ready(token, k)
        cid = create(token, uid, {"media_type": "CAROUSEL", "children": ",".join(kids), "caption": p["caption"]})
    else:
        cid = create(token, uid, {"media_type": "REELS", "video_url": url(p["video"]), "caption": p["caption"],
                                  "share_to_feed": "true", "cover_url": url(p["cover"])}, optional=("cover_url",))
    wait_ready(token, cid)
    mid = call("POST", f"{uid}/media_publish", token, creation_id=cid)["id"]
    if p.get("first_comment"):
        try:
            call("POST", f"{mid}/comments", token, message=p["first_comment"])
            print("  💬 첫 댓글 완료 (고정은 앱에서 길게 눌러 주세요)")
        except ApiError as e:
            print(f"  ⚠️ 첫 댓글 실패: {str(e)[:150]} → 앱에서 직접 달아 주세요")
    return mid


def due_posts(schedule, posted, now):
    out = []
    for p in sorted(schedule, key=lambda x: x["when"]):
        if not p.get("auto", True) or str(p["n"]) in posted:
            continue
        if dt.datetime.fromisoformat(p["when"]) <= now:
            out.append(p)
    return out


def norm(text):
    return re.sub(r"\s+", "", text or "")[:40]


def already_on_instagram(token, uid):
    """계정에 최근 올라간 글의 앞부분 모음 (앱으로 직접 올린 글과 겹치지 않게)."""
    try:
        data = call("GET", f"{uid}/media", token, fields="caption", limit="50").get("data", [])
        return {norm(m.get("caption")) for m in data if m.get("caption")}
    except ApiError as e:
        print(f"  (최근 게시물 확인 생략: {str(e)[:100]})")
        return set()


def main():
    dry = os.environ.get("DRY_RUN", "false").lower() == "true"
    base = os.environ.get("MEDIA_BASE_URL", "").strip()
    token = os.environ.get("IG_TOKEN", "").strip()
    now = dt.datetime.fromisoformat(os.environ["NOW"]) if os.environ.get("NOW") else dt.datetime.now(KST)
    schedule = json.load(open("schedule.json", encoding="utf-8"))
    posted = json.load(open("posted.json", encoding="utf-8"))
    due = due_posts(schedule, posted, now)
    print(f"지금(한국): {now:%m/%d %H:%M} · 올릴 차례: {[p['n'] for p in due] or '없음'}")
    upcoming = [p for p in sorted(schedule, key=lambda x: x["when"]) if str(p["n"]) not in posted and p not in due][:3]
    for p in upcoming:
        print(f"  다음 예정: {p['n']}번 {p['title']} ({p['when'][5:16].replace('T', ' ')})")

    if dry:
        print("\n🧪 연습 실행: 실제로 올리지 않고 점검만 해요.")
        problems = 0
        if not base:
            print("❌ MEDIA_BASE_URL(사진 주소)이 비어 있어요."); problems += 1
        for p in schedule:
            files = p.get("images", []) + [p[k] for k in ("video", "cover") if p.get(k)]
            for f in files:
                if not os.path.exists(f):
                    print(f"❌ 파일 없음: {f}"); problems += 1
            if base:
                f = files[0]
                try:
                    with urllib.request.urlopen(urllib.request.Request(base.rstrip('/') + '/' + f, method="HEAD"), timeout=20) as r:
                        ctype = r.headers.get("Content-Type", "")
                    print(f"✅ {p['n']:>2}번 사진 주소 열림 ({ctype})")
                except Exception as e:
                    print(f"❌ {p['n']:>2}번 사진 주소가 안 열려요: {e}"); problems += 1
            if len(p["caption"]) > 2200:
                print(f"❌ {p['n']}번 캡션이 2,200자를 넘어요"); problems += 1
        if token:
            try:
                uid, name = connect(token)
                print(f"✅ 토큰 정상 · 계정: @{name} ({'페이스북' if API == FB_API else '인스타'} 방식)")
            except ApiError as e:
                print(f"❌ 토큰 확인 실패: {e}"); problems += 1
        else:
            print("❌ IG_TOKEN 비밀값이 없어요."); problems += 1
        print("\n결과:", "모두 정상이에요 🎉" if not problems else f"고칠 곳 {problems}개")
        sys.exit(1 if problems else 0)

    if not due:
        return
    if not token or not base:
        # 열쇠를 넣기 전에는 조용히 기다려요 (실패 메일이 쏟아지지 않게)
        print("⏸ IG_TOKEN 이 아직 없어서 쉬어요. 비밀값을 넣으면 다음 실행부터 올라가요.")
        return
    uid, _ = connect(token)
    existing = already_on_instagram(token, uid)
    failed = False
    todo = []
    for p in due:
        if norm(p["caption"]) in existing:
            print(f"⏭ {p['n']}번은 이미 계정에 같은 글이 있어서 건너뛰어요 (두 번 올라가지 않게)")
            posted[str(p["n"])] = {"media_id": None, "at": "이미 올라가 있음"}
            json.dump(posted, open("posted.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        else:
            todo.append(p)
    for p in todo[:MAX_PER_RUN]:
        print(f"\n📤 {p['n']}번 {p['title']} 올리는 중…")
        try:
            mid = publish_post(token, uid, p, base)
            posted[str(p["n"])] = {"media_id": mid, "at": dt.datetime.now(KST).isoformat(timespec="minutes")}
            json.dump(posted, open("posted.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            print(f"  ✅ 올라갔어요! (media {mid})")
            if p.get("keyword"):
                print(f"  🔑 비즈니스 스위트 댓글 키워드 '{p['keyword']}' 켜져 있는지 확인하세요")
        except ApiError as e:
            failed = True
            print(f"  ❌ 실패: {e}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
