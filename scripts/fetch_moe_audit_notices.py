#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
교육부 관할기관 감사정보(boardID=345) 감사결과 수집기 — moe-notices-mvp (로컬 MVP)

무엇을 하는가
  - 교육부 홈페이지 「정보·법령 > 사전정보공표 > 관할기관 감사정보」(boardID=345) 목록을 읽어
    '감사 결과' 글(종합감사·재무감사·특정감사·회계부분감사·부분감사·사안감사 …)만 골라
    정적 JSON `moe-audit-notices.json` 을 만든다. GitHub Actions 에서 하루 2회 실행하는 용도.
  - 목록 표(정적 HTML) → 제목 필터 → **새 boardSeq 의 상세 페이지만** 1회 GET →
    제목·담당부서·등록일·조회수·첨부파일 메타데이터(파일명·용량·확장자·미리보기 주소)를 저장한다.
  - 첨부 파일은 절대 내려받지 않는다. moe.go.kr robots.txt 가 `/*fileDown` 을 차단하므로
    코드가 그 주소를 요청하는 것 자체를 거부한다(파일 다운로드 링크는 저장하지도 않는다).

예의·안전
  - User-Agent 는 식별 가능한 이름(`UniversityAuditNoticeSync/1.0`). 특정 서비스·제품 이름은 넣지 않는다.
  - 모든 요청은 순차 1회씩, 요청 사이 delaySeconds(0.5초) 대기. HTTP 403/429/캡차는 우회·재시도 없이 즉시 중단.
  - 실패(차단·HTML 구조 변경·0행·날짜 파싱 실패 과다·건수 50% 초과 급감)하면 기존 JSON(last-good)을
    건드리지 않고 종료코드≠0 으로 끝난다.
  - 같은 contentHash + 같은 KST 날짜 → 파일을 다시 쓰지 않는다. `--daily-touch` 를 주면 KST 날짜가
    바뀌었을 때 fetchedAt 만 하루 1회 갱신한다.
  - `force_include` / `force_exclude`(boardSeq) 수동 예외가 항상 최우선.

의존성: Python 3.9+ 표준 라이브러리만 사용.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import functools
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

SCHEMA_VERSION = "1.0.0"
KST = dt.timezone(dt.timedelta(hours=9))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SITE_HOST = "www.moe.go.kr"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_FETCH = 2
EXIT_STRUCTURE = 3
EXIT_SAFETY = 4
EXIT_CONFIG = 5

# User-Agent 는 영문 식별 이름만 허용 (공백·괄호·일부 기호 허용, 한글·제어문자 불가)
_UA_ALLOWED_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 ._/\-()]{2,120}$")
_CAPTCHA_RE = re.compile(r"자동\s*입력\s*방지|captcha|로봇이\s*아닌|비정상적인\s*접근|접속이\s*차단", re.IGNORECASE)
# moe.go.kr 이 가끔 HTTP 200 + 1.8KB 짜리 안내 페이지("요청하신 페이지를 찾을수 없습니다 / 유효하지 않은 요청입니다")를 돌려준다.
# 2027-01-01 라이브 수집 중 목록 6페이지·상세 1건에서 실제로 관측 → 정상 응답이 아니므로 그 회차를 중단한다.
_ERROR_PAGE_RE = re.compile(r"요청하신\s*페이지를\s*찾을수?\s*없|유효하지\s*않은\s*요청")


# ──────────────────────────────────────────────
# 오류 타입 (모두 "기존 JSON 유지" 로 이어짐)
# ──────────────────────────────────────────────
class MoeError(Exception):
    exit_code = EXIT_SAFETY


class FetchError(MoeError):
    exit_code = EXIT_FETCH


class BlockedError(FetchError):
    """403 / 429 / 캡차 — 우회하지 않고 즉시 중단."""


class StructureError(MoeError):
    exit_code = EXIT_STRUCTURE


class SafetyError(MoeError):
    exit_code = EXIT_SAFETY


class ConfigError(MoeError):
    exit_code = EXIT_CONFIG


# ──────────────────────────────────────────────
# 작은 유틸
# ──────────────────────────────────────────────
def collapse_ws(s: str) -> str:
    return re.sub(r"[\s\u00a0\u3000]+", " ", s or "").strip()


def norm_header(s: str) -> str:
    return re.sub(r"[\s\u00a0\u3000]+", "", s or "")


def normalize_title(raw: str) -> str:
    """제목 정규화: 공백 정리, 앞의 '제목 : ' 접두어 제거(실제 게시글 1건에서 발견됨)."""
    s = collapse_ws(raw)
    s = re.sub(r"^제목\s*[:：]\s*", "", s)
    return s.strip()


def now_kst(override: str | None = None) -> dt.datetime:
    if override:
        v = override.strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(v)
        if d.tzinfo is None:
            d = d.replace(tzinfo=KST)
        return d.astimezone(KST)
    return dt.datetime.now(KST)


def parse_iso_kst(value: str | None) -> dt.datetime | None:
    try:
        v = str(value or "").strip()
        if not v:
            return None
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(v)
        if d.tzinfo is None:
            d = d.replace(tzinfo=KST)
        return d.astimezone(KST)
    except ValueError:
        return None


def parse_date(raw: str | None) -> str | None:
    """`2026-11-27`, `2026.11.27`, `2026/11/27`, `26.11.27` → 'YYYY-MM-DD'. 실패 시 None."""
    s = collapse_ws(raw or "")
    m = re.match(r"^(\d{4}|\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if not m:
        return None
    y = int(m.group(1))
    if y < 100:
        y += 2000
    try:
        return dt.date(y, int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def read_text_file(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def _save_raw(args, name: str, text: str) -> None:
    """--save-raw DIR: 라이브로 받은 HTML 원문을 그대로 보관한다(오프라인 재현·디버그용)."""
    d = getattr(args, "save_raw", None)
    if not d:
        return
    try:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


# ──────────────────────────────────────────────
# 1) HTTP (순차·저빈도·식별 UA·차단 시 중단)
# ──────────────────────────────────────────────
def check_url_allowed(url: str, cfg: dict) -> None:
    """요청해도 되는 주소인지 확인한다. robots.txt 차단 경로(첨부 다운로드 등)는 요청 자체를 거부."""
    src = cfg["source"]
    low = url.lower()
    for bad in src.get("forbiddenUrlPatterns") or []:
        if bad.lower() in low:
            raise ConfigError(
                f"요청 금지 주소입니다(robots.txt /*fileDown 차단 등): {url} — 첨부 파일은 자동 다운로드하지 않습니다."
            )
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != SITE_HOST:
        raise ConfigError(f"허용되지 않은 도메인입니다: {url}")
    allowed = src.get("allowedPathPrefixes") or ["/boardCnts/listRenew.do", "/boardCnts/viewRenew.do"]
    if parts.path not in allowed:
        raise ConfigError(f"허용되지 않은 경로입니다: {parts.path} ({url})")


def http_get(url: str, user_agent: str, timeout: int) -> str:
    if not _UA_ALLOWED_RE.match(user_agent or ""):
        raise ConfigError("User-Agent 는 영문으로 된 식별 가능한 서비스 이름이어야 합니다.")
    req = urllib.request.Request(url, headers={
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        "Accept-Language": "ko-KR,ko;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read()
    except urllib.error.HTTPError as e:
        retry_after = e.headers.get("Retry-After") if e.headers else None
        if e.code in (403, 429):
            raise BlockedError(
                f"HTTP {e.code} 차단 응답 — 우회·재시도 없이 중단합니다. url={url}"
                + (f", Retry-After={retry_after}" if retry_after else "")
            ) from e
        raise FetchError(f"HTTP {e.code} 응답. url={url}") from e
    except urllib.error.URLError as e:
        raise FetchError(f"네트워크 오류: {e.reason}. url={url}") from e
    except TimeoutError as e:
        raise FetchError(f"응답 시간 초과({timeout}s). url={url}") from e
    if status != 200:
        raise FetchError(f"HTTP {status} 응답. url={url}")
    if not raw or len(raw) < 500:
        raise StructureError(f"응답 본문이 비정상적으로 짧습니다({len(raw)} bytes). url={url}")
    try:
        text = raw.decode(charset, errors="strict")
    except (LookupError, UnicodeDecodeError):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("cp949", errors="replace")
    if _CAPTCHA_RE.search(text[:6000]):
        raise BlockedError(f"캡차·차단 안내 문구가 감지되었습니다 — 우회하지 않고 중단합니다. url={url}")
    if len(text) < 6000 and _ERROR_PAGE_RE.search(text):
        raise FetchError(
            f"교육부 사이트가 HTTP 200 오류 안내 페이지('요청하신 페이지를 찾을 수 없습니다')를 반환했습니다 "
            f"— 일시적 오류로 보고 이번 회차를 중단합니다(다음 회차 재시도). url={url}"
        )
    return text


class Pacer:
    """모든 라이브 요청 사이에 최소 delay 초를 띄운다(첫 요청은 기다리지 않음)."""

    def __init__(self, delay: float, sleep=time.sleep, clock=time.monotonic):
        self.delay = max(0.0, float(delay or 0.0))
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None
        self.count = 0

    def wait(self) -> None:
        if self._last is not None and self.delay > 0:
            remaining = self.delay - (self._clock() - self._last)
            if remaining > 0:
                self._sleep(remaining)
        self._last = self._clock()
        self.count += 1


def list_url(cfg: dict, page: int) -> str:
    return cfg["source"]["listUrl"].format(page=page)


def detail_url(cfg: dict, board_seq: str) -> str:
    return cfg["source"]["viewUrlTemplate"].format(boardSeq=board_seq)


# ──────────────────────────────────────────────
# 2) HTML 파서 (stdlib html.parser)
# ──────────────────────────────────────────────
_GO_VIEW_RE = re.compile(r"goView\(\s*'(\d+)'\s*,\s*'(\d+)'")
_BOARD_SEQ_HREF_RE = re.compile(r"boardSeq=(\d+)")


class _ListParser(HTMLParser):
    """목록 `<table>` 의 thead th 와 tbody 행(셀 텍스트·링크)을 읽는다."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_thead = False
        self.in_tbody = False
        self.headers: list[str] = []
        self.rows: list[dict] = []
        self._th: list[str] | None = None
        self._row: dict | None = None
        self._cell: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "thead":
            self.in_thead = True
        elif tag == "tbody":
            self.in_tbody = True
        elif tag == "th" and self.in_thead:
            self._th = []
        elif tag == "tr" and self.in_tbody:
            self._row = {"cells": []}
        elif tag == "td" and self._row is not None:
            self._cell = {"text": "", "links": []}
        elif self._cell is not None:
            if tag == "a":
                self._cell["links"].append({
                    "href": a.get("href") or "",
                    "onclick": a.get("onclick") or "",
                    "title": a.get("title") or "",
                })
            elif tag == "br":
                self._cell["text"] += " "

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "thead":
            self.in_thead = False
        elif tag == "tbody":
            self.in_tbody = False
        elif tag == "th" and self._th is not None:
            self.headers.append(norm_header("".join(self._th)))
            self._th = None
        elif tag == "td" and self._cell is not None and self._row is not None:
            self._cell["text"] = collapse_ws(self._cell["text"])
            self._row["cells"].append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._th is not None:
            self._th.append(data)
        elif self._cell is not None:
            self._cell["text"] += data


def parse_list_html(html_text: str, cfg: dict, compiled: dict | None = None) -> dict:
    """목록 HTML 한 페이지 → {headers, rows, errors}. 구조가 다르면 StructureError."""
    parser = _ListParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as e:  # noqa: BLE001 - 파서 내부 오류도 구조 이상으로 처리
        raise StructureError(f"목록 HTML 파싱 중 오류: {e}") from e

    headers = parser.headers
    safety = (cfg or {}).get("safety", {})
    required = [norm_header(h) for h in safety.get("requiredListHeaders", ["번호", "제목", "담당부서", "등록일", "조회수"])]
    if not headers:
        raise StructureError("목록 표 헤더(thead th)를 찾지 못했습니다. 게시판 HTML 구조가 바뀐 것 같습니다.")
    missing = [h for h in required if h not in headers]
    if missing:
        raise StructureError(
            "필수 컬럼이 없습니다: " + ", ".join(missing) + " / 발견한 헤더: " + ", ".join(headers)
        )
    idx = {name: i for i, name in enumerate(headers)}
    board_id = str((cfg or {}).get("source", {}).get("boardId", "345"))

    rows: list[dict] = []
    errors: list[str] = []
    for ri, r in enumerate(parser.rows):
        cells = r["cells"]
        if len(cells) < len(headers):
            errors.append(f"row#{ri + 1}: 셀 수({len(cells)})가 헤더 수({len(headers)})보다 적음")
            continue
        try:
            no_raw = cells[idx["번호"]]["text"]
            tcell = cells[idx["제목"]]
            dept = cells[idx["담당부서"]]["text"]
            date_raw = cells[idx["등록일"]]["text"]
            views_raw = cells[idx["조회수"]]["text"]
        except (IndexError, KeyError) as e:
            errors.append(f"row#{ri + 1}: 셀 매핑 실패({e})")
            continue

        seq = ""
        title_attr = ""
        for link in tcell["links"]:
            m = _GO_VIEW_RE.search(link["onclick"]) or _GO_VIEW_RE.search(link["href"])
            if m and m.group(1) == board_id:
                seq = m.group(2)
                title_attr = link["title"]
                break
            m2 = _BOARD_SEQ_HREF_RE.search(link["href"])
            if m2 and "viewRenew" in link["href"]:
                seq = m2.group(1)
                title_attr = link["title"]
                break
        if not seq:
            errors.append(f"row#{ri + 1}: boardSeq(goView)를 찾지 못함 — 제목={tcell['text'][:40]!r}")
            continue

        title = normalize_title(title_attr or tcell["text"])
        if not title:
            errors.append(f"row#{ri + 1}: 제목이 비어 있음 (seq={seq})")
            continue

        rows.append({
            "boardSeq": seq,
            "no": int(re.sub(r"[^\d]", "", no_raw) or 0),
            "title": title,
            "department": collapse_ws(dept),
            "dateRaw": date_raw,
            "date": parse_date(date_raw),
            "views": int(re.sub(r"[^\d]", "", views_raw) or 0),
        })

    empty = (not rows and not errors)
    return {"headers": headers, "rows": rows, "errors": errors, "empty": empty}


class _DetailParser(HTMLParser):
    """상세 페이지 본문 표의 `th(제목) → td(값)` 쌍과 첨부 `<li>` 를 읽는다."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.fields: list[dict] = []
        self._th: list[str] | None = None
        self._td: dict | None = None
        self._li: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "th":
            self._th = []
        elif tag == "td":
            if self._th is not None:
                self._td = {"label": collapse_ws("".join(self._th)), "text": "", "items": []}
                self._th = None
            else:
                self._td = None
            self._li = None
        elif tag == "li" and self._td is not None:
            self._li = {"text": "", "links": [], "cls": a.get("class") or ""}
        elif tag == "a" and self._li is not None:
            self._li["links"].append({
                "href": a.get("href") or "",
                "onclick": a.get("onclick") or "",
                "title": a.get("title") or "",
            })
        elif tag == "br":
            if self._li is not None:
                self._li["text"] += " "
            elif self._td is not None:
                self._td["text"] += " "

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "td":
            if self._td is not None:
                self._td["text"] = collapse_ws(self._td["text"])
                for it in self._td["items"]:
                    it["text"] = collapse_ws(it["text"])
                if self._td["label"]:
                    self.fields.append(self._td)
                self._td = None
            self._li = None
        elif tag == "li":
            if self._li is not None and self._td is not None:
                self._td["items"].append(self._li)
                self._li = None

    def handle_data(self, data):
        if self._li is not None:
            self._li["text"] += data
        elif self._td is not None:
            self._td["text"] += data
        elif self._th is not None:
            self._th.append(data)


_PHONE_RE = re.compile(r"\(?\s*(0\d{1,3}-\d{3,4}-\d{4})\s*\)?")
_SIZE_LABEL_RE = re.compile(r"\[\s*(\d[\d.,]*\s*(?:KB|MB|GB|bytes?|B))\s*\]", re.IGNORECASE)
_NAME_TAG_RE = re.compile(r"^(?:\[(?:붙임|별첨|첨부)\s*\d*\]\s*)+")


def parse_attachments(field: dict | None, cfg: dict) -> list[dict]:
    """첨부 `<li>` → [{name, ext, sizeLabel, previewUrl}]. 다운로드 주소(fileDown)는 저장하지 않는다."""
    out: list[dict] = []
    if not field:
        return out
    tmpl = cfg["source"].get("previewUrlTemplate") or ""
    for it in field.get("items") or []:
        if "attach-notice" in (it.get("cls") or ""):
            continue  # "*안정적인 시스템 운영을 위해 20MB 이상의 파일은…" 안내 행
        txt = it.get("text") or ""
        if not txt or txt.startswith("*"):
            continue
        size_label = None
        name = txt
        # 용량 표기 `[ 1.4 MB ]` 만 찾는다. 파일명 앞의 `[붙임]` 같은 꼬리표를 용량으로 오인하지 않도록 단위를 요구한다.
        m = _SIZE_LABEL_RE.search(txt)
        if m:
            size_label = collapse_ws(m.group(1))
            name = txt[:m.start()]
        name = collapse_ws(name).lstrip("★").strip()
        name = _NAME_TAG_RE.sub("", name).strip()
        if not name:
            continue
        file_seq = ""
        for link in it.get("links") or []:
            for attr in (link.get("onclick") or "", link.get("href") or ""):
                mm = re.search(r"fncFilePreView\(\s*['\"]([0-9a-fA-F]+)['\"]\s*\)", attr)
                if not mm:
                    mm = re.search(r"filePreView\.do\?[^'\"\s]*?seq=([0-9a-fA-F]+)", attr)
                if mm:
                    file_seq = mm.group(1)
                    break
            if file_seq:
                break
        ext = ""
        if "." in name:
            cand = name.rsplit(".", 1)[-1].lower()
            if 1 <= len(cand) <= 5 and re.match(r"^[0-9a-z]+$", cand):
                ext = cand
        preview_url = tmpl.replace("{fileSeq}", file_seq) if (file_seq and tmpl) else None
        out.append({"name": name, "ext": ext, "sizeLabel": size_label, "previewUrl": preview_url})
    return out


def parse_detail_html(html_text: str, cfg: dict, compiled: dict | None = None) -> dict:
    """상세 HTML → {title, date, department, departmentPhone, views, attachments}. 구조가 다르면 StructureError."""
    parser = _DetailParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as e:  # noqa: BLE001
        raise StructureError(f"상세 HTML 파싱 중 오류: {e}") from e

    fields: dict[str, dict] = {}
    for f in parser.fields:
        if f["label"] and f["label"] not in fields:
            fields[f["label"]] = f
    missing = [k for k in ("제목", "등록일") if k not in fields]
    if missing:
        raise StructureError(
            "상세 페이지에서 필수 항목(" + ", ".join(missing) + ")을 찾지 못했습니다 — 상세 HTML 구조가 바뀐 것 같습니다."
        )
    title = normalize_title(fields["제목"]["text"])
    date = parse_date(fields["등록일"]["text"])
    if not title or not date:
        raise StructureError("상세 페이지의 제목 또는 등록일 값이 비어 있습니다 — 구조 변경 의심.")

    dept_raw = (fields.get("담당부서") or {}).get("text", "")
    phone_m = _PHONE_RE.search(dept_raw)
    department_phone = phone_m.group(1) if phone_m else None
    department = collapse_ws(_PHONE_RE.sub(" ", dept_raw))

    views = None
    if "조회수" in fields:
        v = re.sub(r"[^\d]", "", fields["조회수"]["text"])
        views = int(v) if v else None

    return {
        "title": title,
        "date": date,
        "department": department,
        "departmentPhone": department_phone,
        "views": views,
        "attachments": parse_attachments(fields.get("첨부파일"), cfg),
    }


# ──────────────────────────────────────────────
# 3) 설정 컴파일 · 분류
# ──────────────────────────────────────────────
def _compile_list(patterns: list[str], label: str) -> list[tuple[str, re.Pattern]]:
    out = []
    for p in patterns or []:
        try:
            out.append((p, re.compile(p, re.IGNORECASE)))
        except re.error as e:
            raise ConfigError(f"{label} 정규식 오류 {p!r}: {e}") from e
    return out


@functools.lru_cache(maxsize=8)
def compile_config_cached(config_json: str) -> dict:
    cfg = json.loads(config_json)
    compiled: dict = {
        "classify": [],
        "auditType": [],
        "inst": [],
        "kind": [],
    }
    for rule in cfg.get("classificationRules") or []:
        compiled["classify"].append((rule, _compile_list(rule.get("patterns") or [], f"classificationRules[{rule.get('id')}]")))
    for entry in cfg.get("auditTypeRules") or []:
        label, patterns = entry[0], entry[1]
        compiled["auditType"].append((label, _compile_list(patterns or [], f"auditTypeRules[{label}]")))
    for rule in cfg.get("institutionRules") or []:
        compiled["inst"].append((rule, _compile_list(rule.get("patterns") or [], f"institutionRules[{rule.get('id')}]")))
    for entry in cfg.get("institutionKindRules") or []:
        compiled["kind"].append((entry[0], _compile_list(entry[1] or [], f"institutionKindRules[{entry[0]}]")))
    return compiled


def compile_config(cfg: dict) -> dict:
    return compile_config_cached(json.dumps(cfg, ensure_ascii=False, sort_keys=True))


def classify_title(title: str, compiled: dict) -> dict:
    """제목 하나를 규칙 순서대로 처음 일치하는 하나로 판정한다."""
    for rule, patterns in compiled["classify"]:
        for raw, rx in patterns:
            m = rx.search(title)
            if m:
                return {
                    "included": rule.get("decision") == "include",
                    "kind": rule.get("kind"),
                    "kindLabel": rule.get("kindLabel") or rule.get("kind"),
                    "ruleId": rule.get("id"),
                    "matched": m.group(0),
                    "pattern": raw,
                    "why": rule.get("why") or "",
                    "override": None,
                }
    return {
        "included": False,
        "kind": "other",
        "kindLabel": "기타",
        "ruleId": "NO_MATCH",
        "matched": "",
        "pattern": "",
        "why": "감사 결과 문구가 없는 글",
        "override": None,
    }


def apply_overrides(decision: dict, board_seq: str, force_include: set, force_exclude: set) -> dict:
    seq = str(board_seq)
    if seq in force_include:
        d = dict(decision)
        d.update({"included": True, "override": "force_include", "ruleId": "OVERRIDE_FORCE_INCLUDE"})
        return d
    if seq in force_exclude:
        d = dict(decision)
        d.update({"included": False, "override": "force_exclude", "ruleId": "OVERRIDE_FORCE_EXCLUDE"})
        return d
    d = dict(decision)
    d["override"] = None
    return d


def classify_audit_type(title: str, cfg: dict, compiled: dict) -> tuple[str, str]:
    audit_type = "기타"
    for label, patterns in compiled["auditType"]:
        hit = any(rx.search(title) for _, rx in patterns)
        if hit:
            audit_type = label
            break
    raw = ""
    for term in cfg.get("auditTypeRawTerms") or []:
        if term in title:
            raw = term
            break
    return audit_type, raw or audit_type


def classify_institution(title: str, compiled: dict) -> str:
    for rule, patterns in compiled["inst"]:
        if not patterns:
            continue
        for _, rx in patterns:
            if rx.search(title):
                return rule.get("type") or "other"
    return "other"


def classify_institution_kind(name: str, compiled: dict) -> str:
    for kind, patterns in compiled["kind"]:
        if not patterns:
            continue
        for _, rx in patterns:
            if rx.search(name):
                return kind
    return "기타"


_RESULT_CUT_RE = re.compile(
    r"(?:종합|재무|특정|회계\s*부분|부분|사안|실지|실태조사)?\s*감사\s*결과(?:\s*보고서)?|실태조사\s*결과(?:\s*보고서)?"
)
_TRAILING_NOISE_RE = re.compile(r"\s*(공개|및\s*처분\s*내용|등)\s*$")


def extract_institution(title: str, compiled: dict) -> tuple[str, str]:
    """제목에서 (기관명, 법인명) 추출. '학교법인 ○○학원 및 ○○대학교 종합감사 결과' → ('○○대학교', '학교법인 ○○학원')."""
    s = normalize_title(title)
    m = _RESULT_CUT_RE.search(s)
    if m:
        s = s[:m.start()]
    s = s.strip()
    for _ in range(3):
        s2 = _TRAILING_NOISE_RE.sub("", s).strip()
        if s2 == s:
            break
        s = s2
    foundation = ""
    if s.startswith("학교법인") and " 및 " in s:
        left, right = s.split(" 및 ", 1)
        foundation = collapse_ws(left)
        s = collapse_ws(right)
    s = collapse_ws(s)
    return s, foundation


def title_derived(title: str, cfg: dict, compiled: dict) -> dict:
    cls = classify_title(title, compiled)
    atype, araw = classify_audit_type(title, cfg, compiled)
    itype = classify_institution(title, compiled)
    name, foundation = extract_institution(title, compiled)
    return {
        "classification": cls,
        "auditType": atype,
        "auditTypeRaw": araw,
        "institutionType": itype,
        "institutionTypeLabel": (cfg.get("institutionTypeLabels") or {}).get(itype, ""),
        "institutionName": name,
        "foundationName": foundation or None,
        "institutionKind": classify_institution_kind(name or title, compiled),
    }


# ──────────────────────────────────────────────
# 4) 레코드 · 해시 · 쓰기 판단
# ──────────────────────────────────────────────
_HASH_KEYS = (
    "boardSeq", "title", "department", "date", "auditType", "auditTypeRaw",
    "institutionType", "institutionName", "foundationName", "institutionKind",
    "isNewSinceBaseline", "detailStatus",
)


def content_hash(notices: list[dict]) -> str:
    """정렬된 감사결과 목록의 SHA-256. views·fetchedAt 처럼 자주 변하는 값은 제외한다."""
    canon = []
    for n in sorted(notices, key=lambda x: str(x.get("boardSeq"))):
        item = {k: n.get(k) for k in _HASH_KEYS}
        item["attachments"] = [
            {
                "name": a.get("name"),
                "ext": a.get("ext"),
                "sizeLabel": a.get("sizeLabel"),
                "previewUrl": a.get("previewUrl"),
            }
            for a in (n.get("attachments") or [])
        ]
        canon.append(item)
    blob = json.dumps(canon, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def decide_write(existing: dict | None, new_hash: str, now: dt.datetime, daily_touch: bool) -> dict:
    """같은 contentHash + 같은 KST 날짜 → 건너뜀. --daily-touch 는 KST 날짜가 바뀌면 fetchedAt 만 갱신."""
    if not existing or not existing.get("contentHash"):
        return {"write": True, "reason": "first_run"}
    if existing.get("contentHash") != new_hash:
        return {"write": True, "reason": "content_hash_changed"}
    if daily_touch:
        prev = parse_iso_kst(existing.get("fetchedAt"))
        if prev is None or prev.date() != now.date():
            return {"write": True, "reason": "daily_touch"}
        return {"write": False, "reason": "same_hash_same_kst_date"}
    return {"write": False, "reason": "same_hash"}


def is_new_since_baseline(date_str: str | None, cfg: dict) -> bool:
    baseline = str(cfg.get("baselineDate") or "2025-01-01")
    return bool(date_str and date_str >= baseline)


def build_notice(
    board_seq: str,
    no: int | None,
    title: str,
    date_str: str | None,
    department: str,
    department_phone: str | None,
    views: int | None,
    attachments: list[dict],
    detail_status: str,
    detail_fetched_at: str | None,
    cfg: dict,
    compiled: dict,
    first_seen_at: str | None,
    last_seen_at: str,
    seen_in_last_scan: bool,
) -> dict:
    d = title_derived(title, cfg, compiled)
    cls = d["classification"]
    return {
        "boardSeq": str(board_seq),
        "no": no,
        "title": title,
        "department": department or "",
        "departmentPhone": department_phone or None,
        "date": date_str,
        "views": int(views) if views is not None else 0,
        "detailUrl": detail_url(cfg, str(board_seq)),
        "auditType": d["auditType"],
        "auditTypeRaw": d["auditTypeRaw"],
        "institutionType": d["institutionType"],
        "institutionTypeLabel": d["institutionTypeLabel"],
        "institutionName": d["institutionName"],
        "foundationName": d["foundationName"],
        "institutionKind": d["institutionKind"],
        "classification": {
            "ruleId": cls["ruleId"],
            "kind": cls["kind"],
            "kindLabel": cls["kindLabel"],
            "matched": cls["matched"],
        },
        "attachments": attachments,
        "detailStatus": detail_status,
        "detailFetchedAt": detail_fetched_at,
        "isNewSinceBaseline": is_new_since_baseline(date_str, cfg),
        "firstSeenAt": first_seen_at,
        "lastSeenAt": last_seen_at,
        "seenInLastScan": bool(seen_in_last_scan),
    }


def reapply_title_fields(notice: dict, cfg: dict, compiled: dict) -> None:
    """이월한 레코드의 제목 파생 필드를 현재 설정 기준으로 다시 계산한다(첨부·firstSeenAt·views 유지)."""
    d = title_derived(notice.get("title") or "", cfg, compiled)
    cls = d["classification"]
    notice.update({
        "detailUrl": detail_url(cfg, str(notice.get("boardSeq"))),
        "auditType": d["auditType"],
        "auditTypeRaw": d["auditTypeRaw"],
        "institutionType": d["institutionType"],
        "institutionTypeLabel": d["institutionTypeLabel"],
        "institutionName": d["institutionName"],
        "foundationName": d["foundationName"],
        "institutionKind": d["institutionKind"],
        "classification": {
            "ruleId": cls["ruleId"],
            "kind": cls["kind"],
            "kindLabel": cls["kindLabel"],
            "matched": cls["matched"],
        },
        "isNewSinceBaseline": is_new_since_baseline(notice.get("date"), cfg),
    })


# ──────────────────────────────────────────────
# 5) 설정 읽기 · 검증
# ──────────────────────────────────────────────
def load_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError as e:
        raise ConfigError(f"설정 파일이 없습니다: {path}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"설정 JSON 오류({path}): {e}") from e
    for key in ("source", "classificationRules", "auditTypeRules", "institutionRules"):
        if key not in cfg:
            raise ConfigError(f"설정에 필수 키가 없습니다: {key}")
    src = cfg["source"]
    for key in ("listUrl", "viewUrlTemplate", "userAgent", "boardId"):
        if not src.get(key):
            raise ConfigError(f"source.{key} 가 비어 있습니다")
    if "{page}" not in src["listUrl"]:
        raise ConfigError("source.listUrl 에 {page} 자리표시자가 없습니다")
    if "{boardSeq}" not in src["viewUrlTemplate"]:
        raise ConfigError("source.viewUrlTemplate 에 {boardSeq} 자리표시자가 없습니다")
    if not _UA_ALLOWED_RE.match(str(src["userAgent"] or "")):
        raise ConfigError("source.userAgent 는 영문으로 된 식별 가능한 서비스 이름이어야 합니다.")
    if not str(src["boardId"]).isdigit():
        raise ConfigError("source.boardId 는 숫자여야 합니다")
    for key in ("force_include", "force_exclude"):
        vals = cfg.get(key) or []
        if not isinstance(vals, list) or any(not str(v).isdigit() for v in vals):
            raise ConfigError(f"{key} 는 boardSeq 숫자 문자열의 배열이어야 합니다: {vals!r}")
    return cfg


def load_existing(path: str) -> dict | None:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("notices"), list) and d.get("contentHash"):
            return d
    except Exception:  # noqa: BLE001 - 깨진 기존 파일은 없는 것으로 보고, 검증을 통과한 새 내용으로만 교체
        return None
    return None


# ──────────────────────────────────────────────
# 6) 실행
# ──────────────────────────────────────────────
def run(args, fetcher=None) -> int:
    fetcher = fetcher or http_get
    cfg = load_config(args.config)
    compiled = compile_config(cfg)
    now = now_kst(args.now)
    safety = cfg.get("safety", {}) or {}

    pages_n = int(args.pages if args.pages is not None else cfg["source"].get("maxPages", 3))
    if pages_n < 1:
        raise ConfigError("--pages 는 1 이상이어야 합니다")
    delay = args.delay if args.delay is not None else float(cfg["source"].get("delaySeconds", 0.5))
    timeout = int(cfg["source"].get("timeoutSeconds", 25))
    ua = cfg["source"]["userAgent"]

    existing = load_existing(args.output)
    prev_notices: dict[str, dict] = {}
    if existing:
        for n in existing.get("notices") or []:
            if isinstance(n, dict) and n.get("boardSeq"):
                prev_notices[str(n["boardSeq"])] = n

    pacer = Pacer(delay)

    # ── 1) 목록 스캔 ──────────────────────────────────────────────
    rows: list[dict] = []
    row_errors: list[str] = []
    pages_fetched: list[int] = []
    seen: set[str] = set()
    for p in range(1, pages_n + 1):
        if args.html_dir:
            fp = os.path.join(args.html_dir, f"list-page-{p}.html")
            if not os.path.exists(fp):
                if p == 1:
                    raise ConfigError(f"--html-dir 에 list-page-1.html 이 없습니다: {args.html_dir}")
                break
            html_text = read_text_file(fp)
        else:
            url = list_url(cfg, p)
            check_url_allowed(url, cfg)
            pacer.wait()
            html_text = fetcher(url, ua, timeout)
            _save_raw(args, f"list-page-{p}.html", html_text)
        parsed = parse_list_html(html_text, cfg, compiled)
        if parsed.get("empty"):
            if p == 1:
                raise StructureError("목록 표(tbody)에 데이터 행이 없습니다 — 빈 응답이거나 게시판 구조가 바뀐 것 같습니다.")
            break  # 마지막 페이지 다음 = 정상적인 목록 끝
        pages_fetched.append(p)
        row_errors.extend(f"page {p}: {m}" for m in parsed["errors"])
        for r in parsed["rows"]:
            if r["boardSeq"] in seen:
                continue
            seen.add(r["boardSeq"])
            r["page"] = p
            rows.append(r)

    # ── 2) 기본 안전 검증(상세 요청 전에 거른다) ──────────────────────
    min_rows = int(safety.get("minParsedRows", 8))
    if len(rows) < min_rows:
        raise SafetyError(f"파싱한 행이 너무 적습니다: {len(rows)} < 최소 {min_rows} (빈 응답·구조 변경 의심)")
    if row_errors and len(row_errors) / max(1, len(rows)) > float(safety.get("maxRowParseErrorRatio", 0.1)):
        raise SafetyError(
            f"행 파싱 오류가 많습니다: {len(row_errors)}건 / {len(rows)}행 "
            f"(허용 {float(safety.get('maxRowParseErrorRatio', 0.1)):.0%}) — 예: {row_errors[0]}"
        )
    invalid_dates = sum(1 for r in rows if not r.get("date"))
    if len(rows) and invalid_dates / len(rows) > float(safety.get("maxInvalidDateRatio", 0.05)):
        raise SafetyError(
            f"등록일 파싱 실패 비율이 높습니다: {invalid_dates}/{len(rows)} "
            f"(허용 {float(safety.get('maxInvalidDateRatio', 0.05)):.0%})"
        )

    # ── 3) 제목 분류 ──────────────────────────────────────────────
    force_inc = {str(x) for x in (cfg.get("force_include") or [])}
    force_exc = {str(x) for x in (cfg.get("force_exclude") or [])}
    decisions: dict[str, dict] = {}
    for r in rows:
        decisions[r["boardSeq"]] = apply_overrides(classify_title(r["title"], compiled), r["boardSeq"], force_inc, force_exc)
    scanned_included = [r for r in rows if decisions[r["boardSeq"]]["included"]]
    scanned_excluded = [r for r in rows if not decisions[r["boardSeq"]]["included"]]

    # ── 4) 새 글(또는 재시도 대상)만 상세 GET ─────────────────────────
    to_fetch: list[dict] = []
    for r in scanned_included:
        seq = r["boardSeq"]
        prev = prev_notices.get(seq)
        if args.force_refresh or prev is None or prev.get("detailStatus") != "ok":
            to_fetch.append(r)
    to_fetch.sort(key=lambda r: (r.get("date") or "", int(r["boardSeq"])), reverse=True)
    limit = int(cfg["source"].get("maxDetailFetchesPerRun", 30))
    deferred = to_fetch[limit:]
    to_fetch = to_fetch[:limit]

    details: dict[str, dict | None] = {}
    details_fetched = 0
    for r in to_fetch:
        seq = r["boardSeq"]
        if args.html_dir:
            fp = os.path.join(args.html_dir, f"detail-{seq}.html")
            if os.path.exists(fp):
                details[seq] = parse_detail_html(read_text_file(fp), cfg, compiled)
                details_fetched += 1
            else:
                details[seq] = None  # 오프라인 fixtures 에 없는 상세
        else:
            url = detail_url(cfg, seq)
            check_url_allowed(url, cfg)
            pacer.wait()
            html_text = fetcher(url, ua, timeout)
            _save_raw(args, f"detail-{seq}.html", html_text)
            details[seq] = parse_detail_html(html_text, cfg, compiled)
            details_fetched += 1

    # ── 5) 레지스트리 병합(신규 + 갱신 + 이월) ─────────────────────────
    now_iso = now.isoformat(timespec="seconds")
    notices_by_seq: dict[str, dict] = {}
    new_count = 0

    for r in scanned_included:
        seq = r["boardSeq"]
        prev = prev_notices.get(seq)
        if prev is None:
            new_count += 1
        title = r["title"]
        date_str = r.get("date") or (prev or {}).get("date")
        department = r.get("department") or (prev or {}).get("department") or ""
        dept_phone = (prev or {}).get("departmentPhone") or None
        views = r.get("views", 0)
        attachments = (prev or {}).get("attachments") or []
        detail_status = "pending"
        detail_fetched_at = None

        fresh = details.get(seq)
        if fresh is not None:
            title = fresh["title"] or title
            date_str = fresh["date"] or date_str
            department = fresh["department"] or department
            dept_phone = fresh["departmentPhone"] or dept_phone
            views = fresh["views"] if fresh["views"] is not None else views
            attachments = fresh["attachments"]
            detail_status = "ok"
            detail_fetched_at = now_iso
        elif prev is not None and prev.get("detailStatus") == "ok" and not args.force_refresh:
            # 이미 상세를 받아 둔 글 — 다시 요청하지 않고 목록 쪽 정보만 갱신
            views = prev.get("views", views)
            attachments = prev.get("attachments") or []
            detail_status = "ok"
            detail_fetched_at = prev.get("detailFetchedAt")
        elif seq in details and details[seq] is None:
            detail_status = "fixture_missing"
        else:
            detail_status = (prev or {}).get("detailStatus") or "pending"
            if detail_status == "ok":
                detail_status = "ok"
            detail_fetched_at = (prev or {}).get("detailFetchedAt")

        notices_by_seq[seq] = build_notice(
            board_seq=seq,
            no=r.get("no"),
            title=title,
            date_str=date_str,
            department=department,
            department_phone=dept_phone,
            views=views,
            attachments=attachments,
            detail_status=detail_status,
            detail_fetched_at=detail_fetched_at,
            cfg=cfg,
            compiled=compiled,
            first_seen_at=(prev or {}).get("firstSeenAt") or now_iso,
            last_seen_at=now_iso,
            seen_in_last_scan=True,
        )

    carried = 0
    dropped: list[dict] = []
    scanned_seqs = {r["boardSeq"] for r in rows}
    if cfg.get("carryOverPreviousNotices", True) and prev_notices:
        for seq, prev in prev_notices.items():
            if seq in notices_by_seq:
                continue
            if seq in scanned_seqs:
                # 이번 스캔에 보였는데 제외 판정(제목 변경·규칙 변경·force_exclude)
                dropped.append({
                    "boardSeq": seq, "title": prev.get("title"),
                    "reason": decisions.get(seq, {}).get("ruleId", "RECLASSIFIED"),
                })
                continue
            if seq in force_exc:
                dropped.append({"boardSeq": seq, "title": prev.get("title"), "reason": "OVERRIDE_FORCE_EXCLUDE"})
                continue
            n = copy.deepcopy(prev)
            reapply_title_fields(n, cfg, compiled)
            n["seenInLastScan"] = False
            notices_by_seq[seq] = n
            carried += 1

    notices = sorted(
        notices_by_seq.values(),
        key=lambda n: (n.get("date") or "", int(str(n.get("boardSeq", "0")) or 0)),
        reverse=True,
    )

    # ── 6) 누적 건수 안전 검증(급감) ─────────────────────────────────
    min_prev = int(safety.get("dropCheckMinPrevious", 5))
    max_drop = float(safety.get("maxDropRatio", 0.5))
    if existing and len(prev_notices) >= min_prev and len(notices) < len(prev_notices) * (1 - max_drop):
        raise SafetyError(
            f"누적 감사결과 건수가 급감했습니다: 직전 {len(prev_notices)}건 → 이번 {len(notices)}건 "
            f"(허용 하락률 {max_drop:.0%}). 필터 설정·force_exclude·게시판 구조를 확인하세요."
        )
    prev_stats = (existing or {}).get("stats") or {}
    if existing and prev_stats.get("pagesScanned") == pages_fetched and prev_stats.get("scannedIncluded") is not None:
        prev_sc = int(prev_stats.get("scannedIncluded") or 0)
        if prev_sc >= min_prev and len(scanned_included) < prev_sc * (1 - max_drop):
            raise SafetyError(
                f"이번 스캔의 포함 건수가 급감했습니다: 직전 {prev_sc}건 → 이번 {len(scanned_included)}건 "
                f"(같은 {len(pages_fetched)}페이지 기준, 허용 하락률 {max_drop:.0%})."
            )

    # ── 7) 통계 · 문서 ──────────────────────────────────────────────
    audit_counts: dict[str, int] = {}
    for n in notices:
        audit_counts[n["auditType"]] = audit_counts.get(n["auditType"], 0) + 1
    excluded_by_kind: dict[str, int] = {}
    for r in scanned_excluded:
        k = decisions[r["boardSeq"]]["kind"] or "other"
        excluded_by_kind[k] = excluded_by_kind.get(k, 0) + 1

    stats = {
        "parsed": len(rows),
        "included": len(notices),
        "excluded": len(scanned_excluded),
        "scannedIncluded": len(scanned_included),
        "newNotices": new_count,
        "carriedOver": carried,
        "droppedFromRegistry": len(dropped),
        "detailsFetched": details_fetched,
        "detailsDeferred": sum(1 for n in notices if n.get("detailStatus") == "pending"),
        "rowParseErrors": len(row_errors),
        "invalidDates": invalid_dates,
        "privateUniv": sum(1 for n in notices if n.get("institutionType") == "private_univ"),
        "nationalPublic": sum(1 for n in notices if n.get("institutionType") == "national_public"),
        "other": sum(1 for n in notices if n.get("institutionType") not in ("private_univ", "national_public")),
        "newSinceBaseline": sum(1 for n in notices if n.get("isNewSinceBaseline")),
        "auditTypeCounts": audit_counts,
        "excludedByKind": excluded_by_kind,
    }

    excluded_sample = [
        {
            "boardSeq": r["boardSeq"],
            "title": r["title"],
            "date": r.get("date"),
            "kind": decisions[r["boardSeq"]]["kind"],
            "kindLabel": decisions[r["boardSeq"]]["kindLabel"],
            "ruleId": decisions[r["boardSeq"]]["ruleId"],
            "ruleMatched": decisions[r["boardSeq"]]["matched"],
        }
        for r in sorted(scanned_excluded, key=lambda x: (x.get("date") or "", int(x["boardSeq"])), reverse=True)[:12]
    ]

    freshness = cfg.get("freshness") or {}
    doc = {
        "schemaVersion": SCHEMA_VERSION,
        "sourceUrl": "https://www.moe.go.kr/boardCnts/listRenew.do?boardID={}&m={}".format(
            cfg["source"]["boardId"], cfg["source"].get("menuCode", "041202")
        ),
        "sourceName": "교육부 > 정보·법령 > 사전정보공표 > 관할기관 감사정보",
        "boardId": str(cfg["source"]["boardId"]),
        "filterVersion": cfg.get("configVersion"),
        "baselineDate": cfg.get("baselineDate"),
        "fetchedAt": now_iso,
        "pagesScanned": pages_fetched,
        "contentHash": content_hash(notices),
        "policy": {
            "freshnessOkDays": int(freshness.get("okDays", 7)),
            "freshnessWarnDays": int(freshness.get("warnDays", 14)),
            "autoDownloadAttachments": False,
            "attachmentPolicy": "첨부 파일은 자동으로 내려받지 않는다. moe.go.kr robots.txt 가 첨부 다운로드 경로를 차단하므로 다운로드 주소는 저장하지도 않으며, 파일명·용량·미리보기 주소만 보여 준다. 실제 파일은 detailUrl(교육부 원문)에서 담당자가 직접 받는다.",
            "robots": "moe.go.kr/robots.txt: /boardCnts/ 목록·상세 허용, 첨부 다운로드 경로는 차단(대소문자 변형 포함)",
        },
        "stats": stats,
        "notices": notices,
        "recentExcludedSample": excluded_sample,
    }
    audit = {
        "rows": [
            {"row": r, "decision": decisions[r["boardSeq"]], "included": decisions[r["boardSeq"]]["included"]}
            for r in rows
        ],
        "dropped": dropped,
        "rowErrors": row_errors,
        "warnings": [],
        "stats": stats,
    }

    # ── 8) 쓰기 판단 ────────────────────────────────────────────────
    decision = decide_write(existing, doc["contentHash"], now, bool(args.daily_touch))
    if args.dry_run:
        print(
            f"[moe-notices] DRY-RUN — 쓰기 예정 여부: {decision['write']} ({decision['reason']}) · "
            f"파싱 {stats['parsed']} / 포함 {stats['included']} / 제외 {stats['excluded']} / "
            f"신규 {stats['newNotices']} / 상세 {stats['detailsFetched']}"
        )
        return EXIT_OK

    if decision["write"]:
        out_dir = os.path.dirname(os.path.abspath(args.output))
        os.makedirs(out_dir, exist_ok=True)
        tmp = args.output + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, args.output)

    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(render_report_md(doc, audit, cfg, now.date().isoformat()))

    label = "OK" if decision["write"] else "변경 없음"
    print(
        f"[moe-notices] {label}({decision['reason']}) — 파싱 {stats['parsed']}행 / 포함 {stats['included']}건"
        f"(사립 {stats['privateUniv']} · 국·공립 {stats['nationalPublic']} · 기타 {stats['other']}) / "
        f"제외 {stats['excluded']} / 신규 {stats['newNotices']} / 이월 {stats['carriedOver']} / 상세요청 {stats['detailsFetched']} → "
        f"{args.output} (hash={doc['contentHash'][:19]}…)" + (f" (+보고서 {args.report})" if args.report else "")
    )
    for w in audit["warnings"]:
        print(f"[moe-notices] WARN: {w}", file=sys.stderr)
    return EXIT_OK


# ──────────────────────────────────────────────
# 7) 감사 보고서(Markdown)
# ──────────────────────────────────────────────
def _md(s) -> str:
    return str(s if s is not None else "").replace("|", "\\|").replace("\n", " ")


def render_report_md(doc: dict, audit: dict, cfg: dict, report_date: str) -> str:
    st = doc["stats"]
    lines: list[str] = []
    lines.append(f"# 📰 교육부 감사결과 수집 감사 보고서 — {report_date}")
    lines.append("")
    lines.append(f"- 생성 시각: `{doc['fetchedAt']}` (KST) · 설정 `{doc['filterVersion']}`")
    lines.append(f"- 원본: {doc['sourceUrl']} (스캔 페이지 {doc['pagesScanned']})")
    lines.append(
        f"- 결과: **파싱 {st['parsed']}행 → 이번 스캔 포함 {st['scannedIncluded']}건 / 제외 {st['excluded']}건** · "
        f"누적 레지스트리 **{st['included']}건**(신규 {st['newNotices']} + 이월 {st['carriedOver']}) · "
        f"사립대학 {st['privateUniv']} · 국·공립 {st['nationalPublic']} · 기타 {st['other']} · "
        f"2025~2026 신규 {st['newSinceBaseline']}건"
    )
    lines.append(f"- 상세 페이지 요청 {st['detailsFetched']}건 · 미완(pending/deferred) {st['detailsDeferred']}건 · contentHash `{doc['contentHash']}`")
    lines.append("")

    lines.append("## ✅ 포함된 감사 결과")
    lines.append("")
    lines.append("| # | 등록일 | 기관 | 유형 | 감사종류 | 제목 | 첨부 | 원문 |")
    lines.append("|---:|---|---|---|---|---|---|---|")
    for i, n in enumerate(doc["notices"], 1):
        att = ", ".join(a["name"] for a in (n.get("attachments") or [])) or "—"
        lines.append(
            f"| {i} | {_md(n.get('date'))} | {_md(n.get('institutionName'))} | {_md(n.get('institutionTypeLabel'))} | "
            f"{_md(n.get('auditType'))} | [{_md(n.get('title'))}]({n.get('detailUrl')}) | {_md(att)} | `{n['boardSeq']}` |"
        )
    lines.append("")

    lines.append("## ❌ 제외된 글 (제목 규칙 판정)")
    lines.append("")
    lines.append("| # | 등록일 | 제목 | 종류 | 적용 규칙 | 일치 문구 |")
    lines.append("|---:|---|---|---|---|---|")
    for i, e in enumerate(audit["rows"], 1):
        if e["included"]:
            continue
        r, d = e["row"], e["decision"]
        lines.append(
            f"| {i} | {_md(r.get('date') or r.get('dateRaw'))} | {_md(r['title'])} | {_md(d['kindLabel'])} | "
            f"`{d['ruleId']}` | {_md(d['matched'])} |"
        )
    lines.append("")
    if audit.get("rowErrors"):
        lines.append("## ⚠️ 행 파싱 오류")
        lines.append("")
        for m in audit["rowErrors"]:
            lines.append(f"- {m}")
        lines.append("")
    if audit.get("dropped"):
        lines.append("## ↩️ 레지스트리에서 빠진 글")
        lines.append("")
        for d in audit["dropped"]:
            lines.append(f"- `{d['boardSeq']}` {_md(d['title'])} — {d['reason']}")
        lines.append("")
    lines.append("---")
    lines.append("판정은 제목만으로 한 것이다. 상세 페이지에서는 제목·담당부서·등록일·조회수·첨부 메타데이터만 읽었고 본문·첨부 파일은 내려받지 않았다.")
    lines.append("")
    return "\n".join(lines)


# ──────────────────────────────────────────────
# 8) CLI
# ──────────────────────────────────────────────
def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="교육부 관할기관 감사정보(boardID=345) 감사결과 수집기 (moe-notices-mvp)")
    ap.add_argument("--config", default=os.path.join(SCRIPT_DIR, "moe_filter.json"), help="필터 설정 JSON")
    ap.add_argument("--output", default=os.path.join(SCRIPT_DIR, "moe-audit-notices.json"), help="출력 JSON")
    ap.add_argument("--pages", type=int, default=None, help="스캔할 목록 페이지 수(기본: 설정 source.maxPages=3)")
    ap.add_argument("--daily-touch", action="store_true", help="내용이 그대로여도 KST 날짜가 바뀌면 fetchedAt 만 하루 1회 갱신")
    ap.add_argument("--force-refresh", action="store_true", help="이번 스캔에 포함된 글의 상세를 캐시와 무관하게 다시 요청")
    ap.add_argument("--report", default=None, help="감사 보고서(Markdown) 경로 (선택)")
    ap.add_argument("--html-dir", default=None, help="네트워크 대신 fixtures(list-page-N.html, detail-SEQ.html) 사용")
    ap.add_argument("--delay", type=float, default=None, help="라이브 요청 사이 대기 초(기본: 설정값 0.5)")
    ap.add_argument("--now", default=None, help="기준 시각 ISO8601 (테스트용, 예: 2027-01-01T12:00:00+09:00)")
    ap.add_argument("--dry-run", action="store_true", help="파일을 쓰지 않고 결과 요약만 출력")
    ap.add_argument("--save-raw", default=None, help="라이브로 받은 목록·상세 HTML 원문을 이 폴더에 보관(디버그·fixture용)")
    return ap


def main(argv=None) -> int:
    try:
        args = build_arg_parser().parse_args(argv)
    except SystemExit as e:  # argparse 오류
        return EXIT_USAGE if e.code not in (0, None) else EXIT_OK
    try:
        return run(args)
    except MoeError as e:
        print(f"[moe-notices] ERROR ({type(e).__name__}, exit {e.exit_code}): {e}", file=sys.stderr)
        print("[moe-notices] 기존 moe-audit-notices.json 은 변경하지 않았습니다(last-good 유지).", file=sys.stderr)
        return e.exit_code
    except Exception as e:  # noqa: BLE001
        print(f"[moe-notices] ERROR (예상치 못한 오류): {type(e).__name__}: {e}", file=sys.stderr)
        print("[moe-notices] 기존 moe-audit-notices.json 은 변경하지 않았습니다(last-good 유지).", file=sys.stderr)
        return EXIT_SAFETY


if __name__ == "__main__":
    sys.exit(main())
