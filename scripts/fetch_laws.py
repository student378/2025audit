#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
현행 법령 조문 정적 캐시(laws.json) 수집기 — 2025audit B안

무엇을 하는가
  - 감사 지적사례에서 가장 많이 인용된 상위 20개 법령을 open.law.go.kr Open API로 받아
    조문 단위(제N조·제N조의M)로 분해해 정적 JSON `laws.json`을 만든다.
  - GitHub Actions 주 1회(월요일 06:00 KST) 실행 용도. 앱은 같은 출처의 `laws.json`을
    fetch 해서 칩 클릭 시 앱 안 팝업으로 현행 조문을 보여 준다.

안전 규칙
  - API 인증키(OC)는 오직 환경변수 `LAW_OC` 에서만 읽는다. 키 값을 화면에 출력·로그·파일 저장하지 않는다.
    (laws.json 에는 키가 설정되어 있었다는 불리언 `ocPresent` 만 남는다.)
  - 응답은 법령 20개 × (검색 1 + 본문 1) 을 순차 호출, 호출 사이 `--delay`(기본 0.3초) 대기.
  - User-Agent 는 영문 식별 이름(`LawCacheBuilder/1.0`).
  - 실패(네트워크·라이선스 오류·구조 변경·조문 0건 등) 시 기존 `laws.json`(last-good)을 건드리지 않고
    종료코드≠0 으로 끝난다. 성공 시에만 임시 파일에 완전히 쓴 뒤 `os.replace` 로 원자적 교체한다.
  - `--from-raw <dir>`: 이미 받아 둔 lawService.do 응답 JSON 폴더로 네트워크 없이 동일하게 재현한다.

의존성: Python 3.9+ 표준 라이브러리만 사용.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

SCHEMA_VERSION = 1
KST = dt.timezone(dt.timedelta(hours=9))
USER_AGENT = "LawCacheBuilder/1.0"
BASE_URL = "https://www.law.go.kr/DRF/"
SOURCE_NOTE = "open.law.go.kr Open API (lawSearch.do / lawService.do)"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_FETCH = 2
EXIT_STRUCTURE = 3
EXIT_CONFIG = 4

# B안 수집 대상 — 감사 지적사례 인용 상위 20개 법령(정식명 · 2027-01-01 기준)
TARGET_LAWS = [
    "건설산업기본법",
    "건축법",
    "고등교육법",
    "고등교육법 시행령",
    "공공기록물 관리에 관한 법률",
    "교육공무원법",
    "교육공무원임용령",
    "국가공무원 복무규정",
    "국가공무원법",
    "국가를 당사자로 하는 계약에 관한 법률",
    "국가를 당사자로 하는 계약에 관한 법률 시행령",
    "발명진흥법",
    "사립학교법",
    "사립학교법 시행령",
    "사학기관 재무·회계 규칙",
    "사학기관 재무·회계 규칙에 대한 특례규칙",
    "산업교육진흥 및 산학연협력촉진에 관한 법률",
    "산업교육진흥 및 산학연협력촉진에 관한 법률 시행령",
    "산업안전보건법",
    "아동·청소년의 성보호에 관한 법률",
]

# 중점 표기(ㆍ U+318D, · U+00B7 등)는 법령명 표기가 원문마다 달라 하나로 통일한다.
_DOT_RE = re.compile("[\u318d\u30fb\u2024\u2027\u00b7]")
_STARTUP_ERROR_HINTS = ("사용자 정보 검증", "OPEN API", "인증키", "신청", "등록해 주세요")


class LawSyncError(Exception):
    exit_code = EXIT_STRUCTURE


class FetchError(LawSyncError):
    exit_code = EXIT_FETCH


class StructureError(LawSyncError):
    exit_code = EXIT_STRUCTURE


class ConfigError(LawSyncError):
    exit_code = EXIT_CONFIG


def dot_norm(s):
    return _DOT_RE.sub("·", str(s if s is not None else ""))


def norm_name(s):
    """법령명 정규화 — 중점 통일 + 연속 공백 붕괴 + 앞뒤 공백 제거."""
    return re.sub(r"\s+", " ", dot_norm(s)).strip()


def law_loose(s):
    return re.sub(r"[\s·]", "", norm_name(s))


def as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def to_text(v):
    """Open API 의 반복 요소는 list 또는 단일 dict/str 로 섞여 온다 — 안전하게 문자열화."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "\n".join(x for x in (to_text(i) for i in v) if x is not None)
    if isinstance(v, dict):
        for k in ("content", "내용"):
            if k in v:
                return to_text(v[k])
        return ""
    return str(v)


def iso_from_yyyymmdd(v):
    d = re.sub(r"\D", "", str(v or ""))
    if len(d) < 8:
        return ""
    return "%s-%s-%s" % (d[:4], d[4:6], d[6:8])


def source_url_for(name):
    # law.go.kr 한글주소 규칙(A안 lawArticleUrl 과 동일) — 공백은 %20 로 인코딩한다
    return "https://www.law.go.kr/법령/" + urllib.parse.quote(str(name), safe="")


def law_article_key(no, branch):
    """조문번호 + 조문가지번호 → 조문 키 ('4', '29-2')."""
    num = re.sub(r"\D", "", str(no or ""))
    br = re.sub(r"\D", "", str(branch or ""))
    if not num:
        return ""
    if br and int(br) != 0:
        return "%d-%d" % (int(num), int(br))
    return str(int(num))


def article_no_from_key(key):
    p = str(key).split("-")
    return "제%s조%s" % (p[0], ("의" + p[1]) if len(p) > 1 and p[1] else "")


def build_article_text(unit):
    """조문단위(조문내용 + 항/호/목) → 읽기 좋은 본문 문자열."""
    lines = []

    def add(text, indent=""):
        first = True
        for part in str(text).split("\n"):
            part = part.strip()
            if not part:
                continue
            lines.append((indent + part) if first else part)
            first = False

    add(to_text(unit.get("조문내용")))
    for hang in as_list(unit.get("항")):
        if not isinstance(hang, dict):
            continue
        add(to_text(hang.get("항내용")))
        for ho in as_list(hang.get("호")):
            if not isinstance(ho, dict):
                continue
            add(to_text(ho.get("호내용")), "  ")
            for mok in as_list(ho.get("목")):
                if not isinstance(mok, dict):
                    continue
                add(to_text(mok.get("목내용")), "    ")
    return "\n".join(lines)


def parse_service_response(resp, synced_at, today_kst):
    """lawService.do 응답(법령 딕셔너리) → laws.json 의 law 객체 1개."""
    if not isinstance(resp, dict):
        raise StructureError("응답이 JSON 객체가 아닙니다")
    if isinstance(resp.get("result"), str) or "msg" in resp and "법령" not in resp:
        msg = str(resp.get("result") or resp.get("msg") or "")[:200]
        raise FetchError("open.law.go.kr 응답 오류: %s" % msg)
    lawobj = resp.get("법령")
    if not isinstance(lawobj, dict):
        raise StructureError("응답에 '법령' 이 없습니다")
    basic = lawobj.get("기본정보")
    if not isinstance(basic, dict):
        raise StructureError("응답에 '기본정보' 가 없습니다")

    official_name = re.sub(r"\s+", " ", to_text(basic.get("법령명_한글"))).strip()
    if not official_name:
        raise StructureError("법령명_한글 이 비어 있습니다")
    name = norm_name(official_name)  # 중점 표기(ㆍ→·)는 name 에서만 통일한다

    dept = to_text(basic.get("소관부처")).strip() or to_text(basic.get("소관부처명")).strip()
    effective = iso_from_yyyymmdd(to_text(basic.get("시행일자")))
    promulgated = iso_from_yyyymmdd(to_text(basic.get("공포일자")))
    if not effective:
        raise StructureError("%s: 시행일자 형식 오류" % name)
    upcoming = effective > today_kst
    status = "시행예정" if upcoming else "현행"

    law_id = to_text(basic.get("법령ID")).strip()
    mst = to_text(lawobj.get("법령키")).strip() or to_text(basic.get("법령일련번호")).strip()
    if not law_id and not mst:
        raise StructureError("%s: 법령ID/법령키 없음" % name)

    mst = mst or law_id
    law_id = law_id or mst[:6]

    articles = {}
    jo = lawobj.get("조문") or {}
    units = as_list(jo.get("조문단위") if isinstance(jo, dict) else None)
    for unit in units:
        if not isinstance(unit, dict):
            continue
        if to_text(unit.get("조문여부")).strip() != "조문":
            continue  # '전문'(장·절 제목 등)은 조문이 아니다
        key = law_article_key(unit.get("조문번호"), unit.get("조문가지번호"))
        if not key:
            continue
        text = build_article_text(unit)
        if not text:
            continue
        art_eff = iso_from_yyyymmdd(to_text(unit.get("조문시행일자"))) or effective
        articles[key] = {
            "no": article_no_from_key(key),
            "title": to_text(unit.get("조문제목")).strip(),
            "text": text,
            "effectiveDate": art_eff,
            "contentHash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
        }
    if not articles:
        raise StructureError("%s: 조문이 0건입니다" % name)

    return {
        "name": name,
        "officialName": official_name,
        "lawId": law_id,
        "mst": mst,
        "promulgationNo": to_text(basic.get("공포번호")).strip(),
        "promulgated": promulgated,
        "effectiveDate": effective,
        "dept": dept,
        "revisionType": to_text(basic.get("제개정구분")).strip(),
        "status": status,
        "upcoming": upcoming,
        "sourceUrl": source_url_for(name),
        "updatedAt": synced_at,
        "articles": articles,
    }


def compute_content_hash(laws):
    blob = json.dumps(sorted(laws, key=lambda x: x["name"]), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(blob).hexdigest()


class Fetcher:
    def __init__(self, oc, delay):
        self._oc = oc
        self.delay = max(0.0, float(delay))
        self._count = 0

    def scrub(self, s):
        s = str(s)
        if self._oc:
            s = s.replace(self._oc, "***")
        return s

    def get_json(self, endpoint, params):
        q = dict(params)
        q["OC"] = self._oc
        url = BASE_URL + endpoint + "?" + urllib.parse.urlencode(q)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Accept": "application/json"})
        if self._count > 0 and self.delay > 0:
            time.sleep(self.delay)
        self._count += 1
        try:
            with urllib.request.urlopen(req, timeout=45) as res:
                raw = res.read()
                code = getattr(res, "status", 200)
        except urllib.error.HTTPError as e:
            raise FetchError("%s HTTP %s 오류" % (endpoint, getattr(e, "code", "?")))
        except Exception as e:  # URLError, timeout …
            raise FetchError("%s 요청 실패: %s" % (endpoint, self.scrub(type(e).__name__ + ": " + str(e))[:200]))
        if code != 200:
            raise FetchError("%s HTTP %s" % (endpoint, code))
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise StructureError("%s 응답이 JSON 이 아닙니다" % endpoint)


def search_law(fetcher, name):
    """lawSearch.do → 법령일련번호(MST)·법령ID 찾기."""
    data = fetcher.get_json("lawSearch.do", {"target": "law", "type": "JSON", "query": name, "display": 20})
    if isinstance(data, dict) and (data.get("result") or "").find("실패") >= 0:
        raise FetchError("lawSearch.do 오류: %s" % str(data.get("result"))[:200])
    node = data.get("LawSearch") if isinstance(data, dict) else None
    if not isinstance(node, dict):
        node = data if isinstance(data, dict) else {}
    items = node.get("law")
    if items is None and isinstance(data, dict):
        items = data.get("law")
    items = as_list(items)
    if not items:
        raise StructureError("%s: lawSearch.do 검색 결과 0건" % name)
    want = law_loose(name)
    chosen = None
    for it in items:
        if not isinstance(it, dict):
            continue
        if norm_name(to_text(it.get("법령명한글"))) == want:
            chosen = it
            break
    if chosen is None:
        for it in items:
            if isinstance(it, dict) and law_loose(to_text(it.get("법령명한글"))) == want:
                chosen = it
                break
    if chosen is None:
        chosen = items[0] if isinstance(items[0], dict) else None
    if not chosen:
        raise StructureError("%s: lawSearch.do 결과 형식 오류" % name)
    mst = to_text(chosen.get("법령일련번호")).strip()
    law_id = to_text(chosen.get("법령ID")).strip()
    if not (mst or law_id):
        raise StructureError("%s: 검색 결과에 법령일련번호/법령ID 없음" % name)
    return mst, law_id


def fetch_one(fetcher, name):
    mst, law_id = search_law(fetcher, name)
    params = {"target": "law", "type": "JSON"}
    if mst:
        params["MST"] = mst
    else:
        params["ID"] = law_id
    return fetcher.get_json("lawService.do", params)


def collect_from_raw(raw_dir):
    """--from-raw: 미리 받아 둔 lawService.do 응답 폴더에서 대상 20개 법령을 읽는다."""
    if not os.path.isdir(raw_dir):
        raise ConfigError("--from-raw 폴더가 없습니다: %s" % raw_dir)
    wanted = {law_loose(n): n for n in TARGET_LAWS}
    out = {}
    for fn in sorted(os.listdir(raw_dir)):
        if not fn.lower().endswith(".json"):
            continue
        p = os.path.join(raw_dir, fn)
        try:
            with open(p, encoding="utf-8") as f:
                resp = json.load(f)
        except Exception as e:
            raise StructureError("raw 파일 읽기 실패 %s: %s" % (fn, type(e).__name__))
        lawobj = resp.get("법령") if isinstance(resp, dict) else None
        basic = (lawobj or {}).get("기본정보") if isinstance(lawobj, dict) else None
        if not isinstance(basic, dict):
            raise StructureError("raw 파일 형식 오류: %s" % fn)
        nm = norm_name(to_text(basic.get("법령명_한글")))
        lk = law_loose(nm)
        if lk in wanted:
            out[lk] = resp
    missing = [n for n in TARGET_LAWS if law_loose(n) not in out]
    if missing:
        raise StructureError("raw 에 없는 대상 법령: %s" % ", ".join(missing))
    return [out[law_loose(n)] for n in TARGET_LAWS]


def build_document(law_responses, synced_at, today_kst, oc_present, source_failed=0):
    laws = []
    for resp in law_responses:
        laws.append(parse_service_response(resp, synced_at, today_kst))
    laws.sort(key=lambda x: x["name"])
    names = [x["name"] for x in laws]
    if len(set(names)) != len(names):
        raise StructureError("중복 법령이 있습니다")
    total_articles = sum(len(x["articles"]) for x in laws)
    upcoming = sum(1 for x in laws if x["upcoming"])
    doc = {
        "schemaVersion": SCHEMA_VERSION,
        "syncedAt": synced_at,
        "source": SOURCE_NOTE,
        "ocPresent": bool(oc_present),
        "contentHash": compute_content_hash(laws),
        "stats": {
            "laws": len(laws),
            "articles": total_articles,
            "upcoming": upcoming,
            "failed": int(source_failed),
        },
        "laws": laws,
    }
    return doc


def serialize(doc):
    # laws.json 은 압축(공백 없음) JSON — 법령 배열의 키 정렬은 contentHash 계산에만 사용한다.
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))


def previous_article_count(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return int(d.get("stats", {}).get("articles", 0))
    except Exception:
        return None


def write_atomic(path, text):
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".laws-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_now(s):
    if not s:
        return dt.datetime.now(KST).replace(microsecond=0)
    t = str(s).strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    try:
        d = dt.datetime.fromisoformat(t)
    except Exception:
        raise ConfigError("--now 형식이 ISO-8601 이 아닙니다: %s" % s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=KST)
    return d.astimezone(KST).replace(microsecond=0)


def main(argv=None):
    ap = argparse.ArgumentParser(description="현행 법령 조문 정적 캐시(laws.json) 수집기")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "laws.json"),
                    help="출력 laws.json 경로 (기본: 저장소 루트 laws.json)")
    ap.add_argument("--from-raw", default="", help="미리 받아 둔 lawService.do 응답 폴더 (네트워크 없이 재현)")
    ap.add_argument("--delay", type=float, default=0.3, help="요청 사이 대기 초 (기본 0.3)")
    ap.add_argument("--now", default="", help="동기화 시각 고정 (ISO-8601, 예: 2027-01-01T15:44:10+09:00)")
    args = ap.parse_args(argv)

    synced_dt = parse_now(args.now)
    synced_at = synced_dt.isoformat()
    today_kst = synced_dt.astimezone(KST).date().isoformat()

    oc = os.environ.get("LAW_OC", "").strip()
    fetcher = Fetcher(oc, args.delay) if oc else None

    try:
        if args.from_raw:
            responses = collect_from_raw(args.from_raw)
            # raw 캐시는 키로 받아 둔 응답이므로 오프라인 재현에서도 ocPresent=true 로 같게 둔다(키 값은 저장 안 함)
            oc_present = True
        else:
            if not oc:
                raise ConfigError("환경변수 LAW_OC 가 필요합니다 (값은 출력·저장하지 않습니다)")
            responses = []
            for i, name in enumerate(TARGET_LAWS, 1):
                resp = fetch_one(fetcher, name)
                responses.append(resp)
                print("[%2d/%d] %s" % (i, len(TARGET_LAWS), name))
        doc = build_document(responses, synced_at, today_kst, oc_present)

        out_path = os.path.abspath(args.out)
        prev = previous_article_count(out_path)
        new_cnt = doc["stats"]["articles"]
        if prev and new_cnt < prev * 0.5:
            raise StructureError("조문 수가 기존의 50%% 미만으로 급감했습니다 (%d → %d)" % (prev, new_cnt))

        write_atomic(out_path, serialize(doc))
        print("OK laws=%d articles=%d upcoming=%d contentHash=%s → %s" % (
            doc["stats"]["laws"], doc["stats"]["articles"], doc["stats"]["upcoming"],
            doc["contentHash"], out_path))
        return EXIT_OK
    except LawSyncError as e:
        msg = fetcher.scrub(str(e)) if fetcher else str(e)
        print("실패: %s — 기존 laws.json 은 변경하지 않았습니다." % msg, file=sys.stderr)
        return e.exit_code
    except Exception as e:
        msg = fetcher.scrub(type(e).__name__ + ": " + str(e)) if fetcher else (type(e).__name__ + ": " + str(e))
        print("실패: %s — 기존 laws.json 은 변경하지 않았습니다." % msg[:300], file=sys.stderr)
        return EXIT_STRUCTURE


if __name__ == "__main__":
    sys.exit(main())
