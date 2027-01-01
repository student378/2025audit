// ═══════════════════════════════════════════════════════════════════
// 📰 교육부 감사결과 패널 (moe-audit-notices.json) — 2025audit 통합 스니펫 (moe-notices-mvp)
//
//   · GitHub Actions 가 하루 2회 수집해 만든 정적 JSON(./moe-audit-notices.json)을 읽어
//     「교육부 관할기관 감사정보(boardID=345)」의 감사 '결과'만 카드 패널로 보여 준다.
//   · 2025audit 의 다크 네이비/블루/오렌지 팔레트를 그대로 쓴다(아래 MOE_PALETTE: #0a0e1a · #111827 · #3b82f6 · #f97316).
//   · 기능: 사립대학 ↔ 국·공립 필터 칩, 감사종류 칩, '2025~2026 신규' 배지, 신선도 배지(7일/14일),
//           원문 링크(detailUrl) · 첨부 파일명·용량·미리보기 링크 표시, 마지막 정상본(last-good) 오류 대체.
//   · 첨부 파일 자동 다운로드 없음: 다운로드 주소를 만들지도 쓰지도 않는다(교육부 robots.txt 가
//     첨부 다운로드 경로를 차단). 파일은 detailUrl 의 교육부 원문에서 담당자가 직접 받는다.
//   · sw.js 안내(network-first): 이 JSON 은 `fetch(url, {cache:'no-cache'})` 로 읽는다. 서비스워커의
//     캐시-우선(cache-first) 목록에 moe-audit-notices.json 을 넣지 말고 network-first 로 두거나
//     아예 가로채지 않게 둔다(HTML 과 같은 원칙). sw.js 에 새 파일을 캐시 목록으로 추가했다면 CACHE_NAME 을 올린다.
//   · 이 파일의 순수 함수(moeNoticesFreshness · moeNoticesFilter · moeNoticesPanelHtml 등)는
//     test_moe_collector.py 에서 quickjs 로 직접 실행해 검증한다. 전역 오염 없음(DOM 접근은 mount/load 안에서만).
// ═══════════════════════════════════════════════════════════════════

var MOE_NOTICES_URL = './moe-audit-notices.json';
var MOE_SOURCE_BOARD_URL = 'https://www.moe.go.kr/boardCnts/listRenew.do?boardID=345&m=041202';
var MOE_LASTGOOD_KEY = 'moe-audit-notices:last-good:v1';
var MOE_FRESH_OK_DAYS_DEFAULT = 7;
var MOE_FRESH_WARN_DAYS_DEFAULT = 14;
var MOE_CARD_MAX = 3;
// 2027-01-01: 「최신결과」 탭은 '마지막 업데이트 대학'만 기본 표시한다.
//   마지막 업데이트 묶음 = 가장 최근 발표일로부터 이 일수 안에 올라온 결과(기본 7일)
var MOE_RECENT_WINDOW_DAYS = 7;

var MOE_PALETTE = {
  bg: '#0a0e1a', bg2: '#0f1525', bg3: '#151d35', card: '#111827', card2: '#1a2236',
  border: '#1e2d4a', accent: '#3b82f6', accent2: '#60a5fa', orange: '#f97316',
  green: '#22c55e', yellow: '#eab308', red: '#ef4444',
  text: '#e2e8f0', text2: '#94a3b8', text3: '#64748b'
};
var MOE_INST_STYLE = {
  private_univ: { label: '사립대학', bg: 'rgba(249,115,22,.16)', fg: '#fdba74', bd: 'rgba(249,115,22,.55)' },
  national_public: { label: '국·공립', bg: 'rgba(59,130,246,.18)', fg: '#93c5fd', bd: 'rgba(59,130,246,.55)' },
  other: { label: '기타', bg: 'rgba(148,163,184,.16)', fg: '#cbd5e1', bd: 'rgba(148,163,184,.45)' }
};
var MOE_TYPE_STYLE = { bg: 'rgba(148,163,184,.12)', fg: '#cbd5e1', bd: 'rgba(148,163,184,.32)' };
var MOE_NEW_STYLE = { bg: 'rgba(34,197,94,.16)', fg: '#86efac', bd: 'rgba(34,197,94,.5)' };

// ── 유틸 ─────────────────────────────────────────────────────────────
function moeEsc(s) {
  return String(s === null || s === undefined ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function moeKstDate(ms) {
  var d = new Date(ms + 9 * 3600000);   // KST 고정(+9h, DST 없음)
  return { y: d.getUTCFullYear(), m: d.getUTCMonth() + 1, d: d.getUTCDate() };
}
function moeBadgeHtml(text, style) {
  return '<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-size:10.5px;font-weight:700;line-height:1.55;white-space:nowrap;background:' +
    style.bg + ';color:' + style.fg + ';border:1px solid ' + style.bd + ';">' + moeEsc(text) + '</span>';
}

// ── 신선도 배지 (7일 이내 신선 · 7일 초과 갱신 지연 · 14일 초과 오래된 정보) ──
function moeNoticesFreshness(data, nowMs) {
  var now = (typeof nowMs === 'number') ? nowMs : Date.now();
  var pol = (data && data.policy) || {};
  var okDays = (typeof pol.freshnessOkDays === 'number') ? pol.freshnessOkDays : MOE_FRESH_OK_DAYS_DEFAULT;
  var warnDays = (typeof pol.freshnessWarnDays === 'number') ? pol.freshnessWarnDays : MOE_FRESH_WARN_DAYS_DEFAULT;
  var t = Date.parse((data && data.fetchedAt) || '');
  if (!isFinite(t)) {
    return {
      ageDays: null, level: 'stale', okDays: okDays, warnDays: warnDays,
      badge: '🕘 수집 시각 정보 없음', title: '📰 교육부 감사결과',
      note: '수집 시각을 읽지 못했어요. 오래된 정보일 수 있으니 교육부 원문 게시판을 확인하세요.'
    };
  }
  var ageDays = Math.max(0, Math.floor((now - t) / 86400000));
  var k = moeKstDate(t);
  var dateLabel = k.m + '월 ' + k.d + '일 수집';
  var level = 'ok';
  if (ageDays > warnDays) level = 'stale';
  else if (ageDays > okDays) level = 'warn';
  var badge = '';
  var note = '';
  if (level === 'ok') {
    badge = '🕘 ' + dateLabel + ' · 신선';
  } else if (level === 'warn') {
    badge = '🕘 ' + dateLabel + ' · 갱신 지연(' + ageDays + '일)';
    note = '마지막 수집 후 ' + ageDays + '일이 지났어요. 새 감사 결과가 아직 반영되지 않았을 수 있어요.';
  } else {
    badge = '🕘 ' + dateLabel + ' · 오래된 정보(' + ageDays + '일)';
    note = '마지막 수집 후 ' + ageDays + '일이 지났어요(' + warnDays + '일 초과). 교육부 원문 게시판을 직접 확인하세요.';
  }
  return {
    ageDays: ageDays, level: level, okDays: okDays, warnDays: warnDays,
    badge: badge, note: note, title: (level === 'ok') ? '📰 교육부 감사결과' : '📰 교육부 감사결과 (갱신 지연)'
  };
}

// ── 데이터 조회 · 필터 ────────────────────────────────────────────────
function moeNoticesList(data) {
  return (data && Array.isArray(data.notices)) ? data.notices : [];
}
function moeNoticesCounts(data) {
  var c = { all: 0, private_univ: 0, national_public: 0, other: 0, byAuditType: {}, newSinceBaseline: 0 };
  var list = moeNoticesList(data);
  for (var i = 0; i < list.length; i++) {
    var n = list[i] || {};
    c.all++;
    var it = n.institutionType || 'other';
    if (typeof c[it] !== 'number') c[it] = 0;
    c[it]++;
    var at = n.auditType || '기타';
    c.byAuditType[at] = (c.byAuditType[at] || 0) + 1;
    if (n.isNewSinceBaseline) c.newSinceBaseline++;
  }
  return c;
}
function moeSortNotices(list) {
  return list.slice().sort(function (a, b) {
    var d = String(b.date || '').localeCompare(String(a.date || ''));
    if (d !== 0) return d;
    return (Number(b.boardSeq) || 0) - (Number(a.boardSeq) || 0);
  });
}
// ── '마지막 업데이트' 범위 (scope) ────────────────────────────────────
//   all     : 전체
//   latest  : 마지막 업데이트 묶음 — 최신 발표일 기준 최근 MOE_RECENT_WINDOW_DAYS일 이내 등록분 (기본)
//   lastday : 최근 발표일 당일 등록분만
function moeLatestDate(data) {
  var list = moeNoticesList(data), max = '';
  for (var i = 0; i < list.length; i++) {
    var d = String((list[i] && list[i].date) || '');
    if (d > max) max = d;
  }
  return max;
}
function moeDateMinusDays(iso, days) {
  var t = Date.parse(String(iso || '') + 'T00:00:00Z');
  if (!isFinite(t)) return '';
  return new Date(t - days * 86400000).toISOString().slice(0, 10);
}
function moeScopeOf(n, latest) {
  var d = String((n && n.date) || '');
  if (!latest) return 'all';
  if (d === latest) return 'lastday';
  if (d >= moeDateMinusDays(latest, MOE_RECENT_WINDOW_DAYS)) return 'latest';
  return 'old';
}
function moeScopeCounts(data) {
  var latest = moeLatestDate(data);
  var c = { latest: 0, lastday: 0, all: 0, latestDate: latest, windowFrom: moeDateMinusDays(latest, MOE_RECENT_WINDOW_DAYS) };
  var list = moeNoticesList(data);
  for (var i = 0; i < list.length; i++) {
    var s = moeScopeOf(list[i], latest);
    c.all++;
    if (s === 'lastday') c.lastday++;
    if (s === 'latest' || s === 'lastday') c.latest++;
  }
  return c;
}
function moeInScope(n, scope, latest) {
  scope = scope || 'all';
  if (scope === 'all') return true;
  var s = moeScopeOf(n, latest);
  if (scope === 'lastday') return s === 'lastday';
  return s === 'latest' || s === 'lastday';
}
function moeNoticesFilter(data, state) {
  state = state || {};
  var inst = state.inst || 'all';
  var at = state.auditType || 'all';
  var newOnly = !!state.newOnly;
  var scope = state.scope || 'all';   // 필터 기본값은 '전체' — 화면 기본 선택은 패널이 'latest' 로 넘긴다
  var latest = (scope === 'all') ? '' : moeLatestDate(data);
  var q = String(state.q || '').trim().toLowerCase();
  var out = [];
  var list = moeNoticesList(data);
  for (var i = 0; i < list.length; i++) {
    var n = list[i];
    if (!n) continue;
    if (!moeInScope(n, scope, latest)) continue;
    if (inst !== 'all' && (n.institutionType || 'other') !== inst) continue;
    if (at !== 'all' && (n.auditType || '기타') !== at) continue;
    if (newOnly && !n.isNewSinceBaseline) continue;
    if (q) {
      var hay = [n.title, n.institutionName, n.foundationName, n.department, n.auditType];
      var atts = n.attachments || [];
      for (var j = 0; j < atts.length; j++) hay.push(atts[j] && atts[j].name);
      if (hay.join(' ').toLowerCase().indexOf(q) < 0) continue;
    }
    out.push(n);
  }
  return moeSortNotices(out);
}

// 🗓 감사기간 배지 — 교육부 상세 페이지(viewRenew.do) 본문에서 확인한 값만 표시(미확인은 생략)
function moeNoticePeriodHtml(n, periods) {
  var pm = periods && periods[n && n.boardSeq];
  if (!pm || !pm.p) return '';
  var P = MOE_PALETTE;
  var title = '감사기간: ' + (pm.raw || pm.p);
  /* P0-2(v4): 3구간 감사기간(공주교육대학교)이 360px 화면 밖으로 넘치던 문제 — max-width/ellipsis로 컨테이너 안에 가두고 전체 기간은 title(툴팁)로 보존 */
  return '<span class="moe-period-badge" title="' + moeEsc(title) + '" style="display:inline-block;max-width:100%;white-space:normal;overflow-wrap:anywhere;word-break:break-word;vertical-align:middle;padding:2px 8px;border-radius:10px;font-size:10.5px;font-weight:700;line-height:1.5;background:' + P.card2 + ';color:' + P.accent2 + ';border:1px solid ' + P.accent + ';">🗓 감사기간 ' + moeEsc(pm.p) + '</span>';
}

// ── 행 HTML (원문 링크 + 첨부 파일명·용량·미리보기 · 다운로드 링크 없음) ──
function moeNoticeRowHtml(n, fr, periods) {
  var P = MOE_PALETTE;
  var st = MOE_INST_STYLE[n.institutionType] || MOE_INST_STYLE.other;
  var badges = [moeBadgeHtml(n.institutionTypeLabel || st.label, st)];
  if (n.auditType) badges.push(moeBadgeHtml(n.auditType, MOE_TYPE_STYLE));
  if (n.isNewSinceBaseline) badges.push(moeBadgeHtml('2025~2026 신규', MOE_NEW_STYLE));
  var periodBadge = moeNoticePeriodHtml(n, periods);
  if (periodBadge) badges.push(periodBadge);
  var meta = [];
  if (n.institutionName) meta.push(n.institutionName);
  if (n.foundationName) meta.push(n.foundationName);
  if (n.date) meta.push(n.date + ' 등록');
  if (n.department) meta.push(n.department + (n.departmentPhone ? ' ' + n.departmentPhone : ''));
  if (n.views) meta.push('조회 ' + n.views);

  var atts = n.attachments || [];
  var attHtml = '';
  if (atts.length) {
    var parts = [];
    for (var i = 0; i < atts.length; i++) {
      var a = atts[i] || {};
      var label = '📎 ' + moeEsc(a.name || '첨부파일');
      if (a.sizeLabel) label += ' <span style="color:' + P.text3 + ';">(' + moeEsc(a.sizeLabel) + ')</span>';
      var prev = a.previewUrl
        ? ' <a href="' + moeEsc(a.previewUrl) + '" target="_blank" rel="noopener" style="color:' + P.accent2 + ';text-decoration:underline;">미리보기 ↗</a>'
        : '';
      parts.push('<span style="display:inline-block;margin-right:10px;">' + label + prev + '</span>');
    }
    attHtml = '<div style="margin-top:4px;font-size:11.5px;color:' + P.text2 + ';line-height:1.6;">' + parts.join('') + '</div>';
  } else if (n.detailStatus && n.detailStatus !== 'ok') {
    attHtml = '<div style="margin-top:4px;font-size:11px;color:' + P.text3 + ';">첨부 정보는 다음 확인 때 채워집니다.</div>';
  }

  var old = (fr && fr.level === 'stale') ? 'color:#94a3b8;' : '';
  return '<div style="padding:11px 0;border-top:1px solid ' + P.border + ';">' +
    '<div style="display:flex;gap:5px;flex-wrap:wrap;margin-bottom:5px;">' + badges.join('') + '</div>' +
    '<div style="font-weight:700;font-size:13.5px;line-height:1.55;">' +
      '<a href="' + moeEsc(n.detailUrl || MOE_SOURCE_BOARD_URL) + '" target="_blank" rel="noopener" style="color:' + P.text + ';' + old + 'text-decoration:underline;text-underline-offset:2px;">' +
      moeEsc(n.title || '') + '</a></div>' +
    '<div style="font-size:11.5px;color:' + P.text2 + ';margin-top:3px;line-height:1.55;">' + moeEsc(meta.join(' · ')) + '</div>' +
    attHtml +
  '</div>';
}

function moeNoticesListHtml(data, state, nowMs, periods) {
  var P = MOE_PALETTE;
  var fr = moeNoticesFreshness(data, nowMs);
  var rows = moeNoticesFilter(data, state);
  if (!rows.length) {
    var empty = moeNoticesList(data).length
      ? '조건에 맞는 감사 결과가 없어요. 필터를 바꿔 보세요.'
      : '아직 수집된 감사 결과가 없어요.';
    return '<div style="padding:18px 4px;text-align:center;font-size:12px;color:' + P.text3 + ';">' + empty + '</div>';
  }
  var html = '';
  for (var i = 0; i < rows.length; i++) html += moeNoticeRowHtml(rows[i], fr, periods);
  return html;
}

// ── 필터 칩 ──────────────────────────────────────────────────────────
function moeChipHtml(label, attrName, attrValue, active, count) {
  var P = MOE_PALETTE;
  var style = active
    ? 'background:' + P.accent + ';color:#fff;border:1px solid ' + P.accent + ';'
    : 'background:' + P.card2 + ';color:' + P.text2 + ';border:1px solid ' + P.border + ';';
  return '<button type="button" ' + attrName + '="' + moeEsc(attrValue) + '" style="cursor:pointer;font-family:inherit;font-size:11.5px;font-weight:700;padding:5px 11px;border-radius:999px;' + style + '">' +
    moeEsc(label) + (typeof count === 'number' ? ' <span style="opacity:.75;font-weight:600;">' + count + '</span>' : '') + '</button>';
}

// ── 패널 전체 HTML ────────────────────────────────────────────────────
function moeNoticesPanelHtml(data, state, nowMs, meta) {
  meta = meta || {};
  state = state || {};
  // 2027-01-01: 기본 화면은 '마지막 업데이트 대학'만 (scope 미지정 시 latest)
  if (!state.scope) state = { inst: state.inst, auditType: state.auditType, newOnly: state.newOnly, q: state.q, scope: 'latest' };
  var periods = meta.noticePeriods || null;
  var P = MOE_PALETTE;
  /* P3-1(v4): 인라인 style 속성 안의 큰따옴표가 속성을 깨뜨려 font-family가 탈락하던 문제 → 작은따옴표 */
  var wrap = 'background:' + P.card + ';border:1px solid ' + P.border + ';border-radius:14px;padding:16px 16px 14px;color:' + P.text + ";font-family:'Noto Sans KR','Apple SD Gothic Neo',sans-serif;line-height:1.55;";
  var head = '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
    '<strong style="font-size:14px;letter-spacing:-.2px;">📰 교육부 감사결과</strong>' +
    '<a href="' + MOE_SOURCE_BOARD_URL + '" target="_blank" rel="noopener" style="font-size:11px;font-weight:700;color:' + P.accent2 + ';text-decoration:none;">교육부 원문 게시판 ↗</a>' +
    '</div>';

  var err = meta.error
    ? '<div style="margin:8px 0 2px;padding:8px 10px;border-radius:8px;background:rgba(234,179,8,.12);border:1px solid rgba(234,179,8,.4);color:var(--txt-warn);font-size:11.5px;line-height:1.55;">' +
      '⚠️ ' + (meta.fromLastGood
        ? '최신 목록을 불러오지 못해 <strong>마지막으로 불러온 내용</strong>을 보여 드려요. (' + moeEsc(meta.error) + ')'
        : '교육부 감사결과 목록을 불러오지 못했어요. (' + moeEsc(meta.error) + ')') + '</div>'
    : '';

  if (!data) {
    return '<div class="moe-notices-panel" style="' + wrap + '">' + head +
      '<div style="margin-top:10px;padding:12px;border-radius:10px;background:' + P.bg2 + ';border:1px solid ' + P.border + ';font-size:12px;color:' + P.text2 + ';line-height:1.65;">' +
      '교육부 감사결과 목록을 불러오지 못했어요.<br>교육부 홈페이지의 <strong>관할기관 감사정보</strong> 게시판에서 직접 확인해 주세요.<br>' +
      '<a href="' + MOE_SOURCE_BOARD_URL + '" target="_blank" rel="noopener" style="display:inline-block;margin-top:6px;font-weight:700;color:' + P.accent2 + ';">교육부 관할기관 감사정보 ›</a></div></div>';
  }

  var fr = moeNoticesFreshness(data, nowMs);
  var counts = moeNoticesCounts(data);
  var sc = moeScopeCounts(data);
  var types = Object.keys(counts.byAuditType).sort(function (a, b) { return counts.byAuditType[b] - counts.byAuditType[a]; });

  var sub = '<div style="margin-top:4px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;font-size:11px;color:' + P.text3 + ';">' +
    '<span>' + (fr.level === 'ok'
      ? '🕘 <span style="color:var(--txt-ok);font-weight:700;">' + moeEsc(fr.badge) + '</span>'
      : (fr.level === 'warn'
        ? '🕘 <span style="color:var(--txt-warn);font-weight:700;">' + moeEsc(fr.badge) + '</span>'
        : '🕘 <span style="color:var(--txt-warn2);font-weight:700;">' + moeEsc(fr.badge) + '</span>')) + '</span>' +
    '<span>누적 <strong style="color:' + P.text + ';">' + counts.all + '</strong>건 · 사립대학 ' + counts.private_univ + ' · 국·공립 ' + counts.national_public + (counts.other ? ' · 기타 ' + counts.other : '') + '</span>' +
    '</div>';
  var noteBox = fr.note
    ? '<div style="margin-top:8px;padding:7px 10px;border-radius:8px;background:rgba(234,179,8,.10);border:1px solid rgba(234,179,8,.35);color:var(--txt-warn);font-size:11.5px;font-weight:600;line-height:1.55;">⚠️ ' + moeEsc(fr.note) + '</div>'
    : '';

  // ── 마지막 업데이트 범위 칩 (기본 = 마지막 업데이트 묶음) ──
  var scopeChips = moeChipHtml('🆕 마지막 업데이트', 'data-moe-scope', 'latest', (state.scope || 'latest') === 'latest', sc.latest) +
    moeChipHtml('📅 최근 발표일', 'data-moe-scope', 'lastday', state.scope === 'lastday', sc.lastday) +
    moeChipHtml('2025~2026 전체', 'data-moe-scope', 'all', state.scope === 'all', sc.all);
  var scopeNote = '<div style="margin-top:7px;font-size:11px;color:' + P.text3 + ';line-height:1.6;">🆕 <strong style="color:' + P.accent2 + ';">마지막 업데이트</strong> = 가장 최근 발표일 ' +
    moeEsc(sc.latestDate || '—') + ' 기준 최근 ' + MOE_RECENT_WINDOW_DAYS + '일(' + moeEsc(sc.windowFrom || '—') + '~' + moeEsc(sc.latestDate || '—') + ') 안에 올라온 결과만 보여 줘요. ' +
    '<span style="color:' + P.text2 + ';">지금 <strong style="color:' + P.text + ';">' + sc.latest + '건</strong> · 전체 ' + sc.all + '건</span>' +
    (state.scope === 'latest' ? '' : '') + '</div>';

  var instChips = moeChipHtml('전체', 'data-moe-inst', 'all', (state.inst || 'all') === 'all', counts.all) +
    moeChipHtml('🟠 사립대학', 'data-moe-inst', 'private_univ', state.inst === 'private_univ', counts.private_univ) +
    moeChipHtml('🔵 국·공립', 'data-moe-inst', 'national_public', state.inst === 'national_public', counts.national_public) +
    (counts.other ? moeChipHtml('기타', 'data-moe-inst', 'other', state.inst === 'other', counts.other) : '');

  var typeChips = moeChipHtml('감사종류 전체', 'data-moe-audit', 'all', (state.auditType || 'all') === 'all');
  for (var i = 0; i < types.length; i++) {
    typeChips += moeChipHtml(types[i], 'data-moe-audit', types[i], state.auditType === types[i], counts.byAuditType[types[i]]);
  }

  var newBtnStyle = state.newOnly
    ? 'background:' + P.green + ';color:var(--newbadge-fg);border:1px solid ' + P.green + ';'
    : 'background:' + P.card2 + ';color:' + P.text2 + ';border:1px solid ' + P.border + ';';
  var newBtn = '<button type="button" data-moe-newonly="1" style="cursor:pointer;font-family:inherit;font-size:11.5px;font-weight:800;padding:5px 11px;border-radius:999px;' + newBtnStyle + '">✨ 2025~2026 신규' + (counts.newSinceBaseline ? ' ' + counts.newSinceBaseline : '') + '</button>';

  var search = '<input type="search" class="moe-search-input" data-moe-q="1" value="' + moeEsc(state.q || '') + '" placeholder="기관명 · 제목 검색" ' +
    'style="flex:1;min-width:130px;background:' + P.bg2 + ';border:1px solid ' + P.border + ';border-radius:8px;color:' + P.text + ';font-family:inherit;font-size:12px;padding:6px 10px;outline:none;">';

  var filters = '<div style="margin-top:11px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">' + scopeChips + '</div>' + scopeNote +
    '<div style="margin-top:9px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">' + instChips + '</div>' +
    '<div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">' + newBtn + typeChips + '</div>' +
    '<div style="margin-top:7px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">' + search +
      '<span style="font-size:11px;color:' + P.text3 + ';">표시 <strong data-moe-count style="color:' + P.text + ';">' + moeNoticesFilter(data, state).length + '</strong>건</span></div>';

  var listHost = '<div data-moe-list style="margin-top:8px;">' + moeNoticesListHtml(data, state, nowMs, periods) + '</div>';

  var foot = '<div style="margin-top:8px;padding-top:9px;border-top:1px dashed ' + P.border + ';font-size:11px;color:' + P.text3 + ';line-height:1.65;">' +
    '출처: 교육부 「관할기관 감사정보」(boardID=345) · 자동 수집 시각은 위 배지 참고<br>' +
    '🗓 감사기간은 각 결과의 <strong>교육부 원문 상세 페이지 본문</strong>에서 확인한 값이에요(본문에 없는 건 표시하지 않아요).<br>' +
    '첨부 파일은 자동으로 내려받지 않아요. 파일명·용량만 보여 드리며, 실제 파일은 <strong>원문(제목 링크)</strong>에서 직접 받으세요.' +
    '</div>';

  return '<div class="moe-notices-panel" style="' + wrap + '">' + head + sub + err + noteBox + filters + listHost + foot + '</div>';
}

// ── 채팅 응답에 붙이는 짧은 카드 (질문에 교육부/감사결과 의도가 있을 때만) ──
var MOE_ASK_RE = /(교육부\s*감사|관할기관|감사\s*결과|감사결과|새\s*감사|최신\s*감사|교육부.*감사|감사.*교육부)/;

function moeAuditNoticeCardHtml(q, data, nowMs, periods) {
  if (!MOE_ASK_RE.test(String(q || ''))) return '';
  var P = MOE_PALETTE;
  if (!data) {
    return '<div style="background:' + P.card + ';border:1px solid ' + P.border + ';border-radius:12px;padding:12px 14px;font-size:12.5px;line-height:1.6;color:' + P.text + ';">' +
      '<strong>📰 교육부 감사결과</strong><div style="color:' + P.text2 + ';margin-top:4px;">교육부 감사결과 목록을 지금 불러오지 못했어요. 교육부 원문 게시판에서 확인해 주세요.</div>' +
      '<div style="margin-top:6px;"><a href="' + MOE_SOURCE_BOARD_URL + '" target="_blank" rel="noopener" style="font-weight:700;color:' + P.accent2 + ';">교육부 관할기관 감사정보 ›</a></div></div>';
  }
  var fr = moeNoticesFreshness(data, nowMs);
  var counts = moeNoticesCounts(data);
  var top = moeSortNotices(moeNoticesList(data)).slice(0, MOE_CARD_MAX);
  var rows = '';
  for (var i = 0; i < top.length; i++) rows += moeNoticeRowHtml(top[i], fr, periods);
  return '<div style="background:' + P.card + ';border:1px solid ' + P.border + ';border-left:4px solid ' + P.accent + ';border-radius:12px;padding:12px 14px;color:' + P.text + ';font-family:inherit;font-size:12.5px;line-height:1.6;">' +
    '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">' +
      '<strong>' + moeEsc(fr.title) + '</strong><span style="font-size:11px;font-weight:700;color:' + (fr.level === 'ok' ? 'var(--txt-ok)' : 'var(--txt-warn)') + ';">' + moeEsc(fr.badge) + '</span></div>' +
    '<div style="font-size:11.5px;color:' + P.text2 + ';margin-top:3px;">최근 감사결과 ' + top.length + '건 · 누적 ' + counts.all + '건(사립대학 ' + counts.private_univ + ' · 국·공립 ' + counts.national_public + ') · 2025~2026 신규 ' + counts.newSinceBaseline + '건</div>' +
    (fr.note ? '<div style="margin-top:6px;padding:6px 9px;border-radius:8px;background:rgba(234,179,8,.10);border:1px solid rgba(234,179,8,.35);color:var(--txt-warn);font-size:11.5px;font-weight:600;">⚠️ ' + moeEsc(fr.note) + '</div>' : '') +
    rows +
    '<div style="margin-top:8px;font-size:11px;color:' + P.text3 + ';">제목·첨부 파일명만 보여 드려요. 자세한 내용은 원문에서 확인하세요.</div>' +
    '<div style="margin-top:5px;"><a href="' + MOE_SOURCE_BOARD_URL + '" target="_blank" rel="noopener" style="font-weight:700;color:' + P.accent2 + ';">교육부 관할기관 감사정보 ›</a></div>' +
  '</div>';
}

// ── 불러오기 (정적 JSON · network-first / no-cache · 실패 시 last-good) ──
var _moeState = null;
function moeReadLastGood() {
  try {
    if (typeof localStorage === 'undefined') return null;
    var raw = localStorage.getItem(MOE_LASTGOOD_KEY);
    if (!raw) return null;
    var d = JSON.parse(raw);
    return (d && Array.isArray(d.notices)) ? d : null;
  } catch (e) { return null; }
}
function moeWriteLastGood(d) {
  try { if (typeof localStorage !== 'undefined') localStorage.setItem(MOE_LASTGOOD_KEY, JSON.stringify(d)); } catch (e) { /* 저장 공간 부족 등은 무시 */ }
}
function loadMoeAuditNotices(force) {
  if (_moeState && !force) return Promise.resolve(_moeState);
  return fetch(MOE_NOTICES_URL, { cache: 'no-cache' })
    .then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    })
    .then(function (d) {
      if (!d || !Array.isArray(d.notices)) throw new Error('moe-audit-notices.json 형식 오류');
      moeWriteLastGood(d);
      _moeState = { data: d, error: null, fromLastGood: false };
      return _moeState;
    })
    .catch(function (e) {
      var lg = moeReadLastGood();
      _moeState = { data: lg, error: String((e && e.message) || e), fromLastGood: !!lg };
      return _moeState;
    });
}

// ── 패널 부착(클릭·검색 위임) ────────────────────────────────────────
function mountMoeNotices(container, opts) {
  opts = opts || {};
  var state = { inst: 'all', auditType: 'all', newOnly: false, q: '', scope: 'latest' };
  var current = { data: opts.data || null, meta: opts.meta || null, periods: opts.noticePeriods || null };

  function metaFor() {
    var m = {};
    for (var k in (current.meta || {})) m[k] = current.meta[k];
    if (current.periods) m.noticePeriods = current.periods;
    return m;
  }
  function paint() {
    container.innerHTML = moeNoticesPanelHtml(current.data, state, opts.nowMs, metaFor());
  }
  function updateList() {
    if (!current.data) return;
    var host = container.querySelector('[data-moe-list]');
    if (host) host.innerHTML = moeNoticesListHtml(current.data, state, opts.nowMs, current.periods);
    var cnt = container.querySelector('[data-moe-count]');
    if (cnt) cnt.textContent = String(moeNoticesFilter(current.data, state).length);
  }
  function closestAttr(node, names) {
    while (node && node !== container) {
      if (node.getAttribute) {
        for (var i = 0; i < names.length; i++) if (node.getAttribute(names[i]) !== null) return node;
      }
      node = node.parentNode;
    }
    return null;
  }

  if (typeof container.addEventListener === 'function') {
    container.addEventListener('click', function (ev) {
      var t = closestAttr(ev.target, ['data-moe-scope', 'data-moe-inst', 'data-moe-audit', 'data-moe-newonly']);
      if (!t) return;
      var v;
      if ((v = t.getAttribute('data-moe-scope')) !== null) state.scope = v;
      else if ((v = t.getAttribute('data-moe-inst')) !== null) state.inst = v;
      else if ((v = t.getAttribute('data-moe-audit')) !== null) state.auditType = v;
      else state.newOnly = !state.newOnly;
      paint();
    });
    container.addEventListener('input', function (ev) {
      var t = ev.target;
      if (t && t.getAttribute && t.getAttribute('data-moe-q') !== null) {
        state.q = t.value || '';
        updateList();
      }
    });
  }

  paint();

  if (opts.autoLoad && !opts.data) {
    loadMoeAuditNotices(true).then(function (st) {
      current.data = st.data;
      current.meta = { error: st.error, fromLastGood: st.fromLastGood };
      paint();
    });
    return null;
  }
  return { paint: paint, state: state };
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    moeNoticesFreshness: moeNoticesFreshness,
    moeNoticesFilter: moeNoticesFilter,
    moeNoticesPanelHtml: moeNoticesPanelHtml,
    moeNoticesListHtml: moeNoticesListHtml,
    moeNoticesCounts: moeNoticesCounts,
    moeAuditNoticeCardHtml: moeAuditNoticeCardHtml,
    mountMoeNotices: mountMoeNotices,
    loadMoeAuditNotices: loadMoeAuditNotices,
    moeLatestDate: moeLatestDate,
    moeScopeOf: moeScopeOf,
    moeScopeCounts: moeScopeCounts,
    moeNoticePeriodHtml: moeNoticePeriodHtml
  };
}
