// Service Worker — 감사 지적사항 현황판
// ⚠️ 배포할 때마다 아래 버전 문자열을 반드시 올리세요 (v8, v9, ...)
// v9 (2027-01-01): Stage 1 + 교육부 최신결과 통합 — moe-audit-notices.json 을 network-first 로 전환, 스니펫 프리캐시 추가
// v10 (2027-01-01): 뉴버전(modern) v2 디자인 고도화 — index.html 갱신, 캐시 버전 올려 모바일 PWA 즉시 반영
// v11 (2027-01-01): 법령 직링크(⚖️ 현행 법령 칩·현행 법령 검색 모드) — index.html 갱신, moe-audit-notices.json network-first 유지
// v12 (2027-01-01): B안 앱 안 현행 법령 조문 팝업(laws.json 정적 캐시) — index.html 갱신, laws.json network-first 추가
// v13 (2027-01-01): 감사기간 배지(AUDIT_PERIODS 내장) + 「최신결과」 탭 기본 '마지막 업데이트 대학' + 공지별 감사기간 — index.html·moe_notices_snippet.js 갱신
// v14 (2027-01-01): 화면 버전 ④ '💎 개선판(pro)' 추가(총 4버전) + 공통 버그 수리(챗봇 order·MOE 배지 넘침·onPdfLoad·360px 헤더/탭바) — index.html·moe_notices_snippet.js 갱신
// v15 (2027-01-01): 챗봇 환영 카드 미니 요약 3박스 '9,755억' 한 줄 표시(360/390px, 4테마 공통) — index.html 갱신
// v16 (2027-01-01): AI챗봇 탭 활성 시 상단 KPI·빈 여백(.main) 숨김 — 챗봇이 헤더 바로 아래 밀착(4테마 공통) — index.html 갱신
const CACHE_NAME = 'audit-v16';

// 오프라인 폴백 및 아이콘 등 자주 안 바뀌는 자산만 캐시 우선으로 미리 저장
// ※ moe-audit-notices.json · laws.json 은 여기(CORE)에 넣지 않는다 — 아래 network-first 분기에서만 다룬다.
const CORE = [
  './index.html',
  './manifest.json',
  './icon-192.png',
  './icon-512.png',
  './og-image.png',
  './moe_notices_snippet.js',
];
const CDN = [
  'https://fonts.googleapis.com/css2?family=Noto+Sans+KR:wght@300;400;500;700;900&display=swap',
  'https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js',
];

// ── 설치: 핵심 파일 캐싱 (CDN 실패는 무시)
self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(CORE))
      .then(() => caches.open(CACHE_NAME)
        .then(cache => Promise.allSettled(CDN.map(url => cache.add(url))))),
  );
  self.skipWaiting();
});

// ── 활성화: 구버전 캐시 전체 삭제 + 열려 있는 탭도 즉시 새 워커가 제어
self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function isHtmlRequest(request) {
  return request.mode === 'navigate' ||
         (request.headers.get('accept') || '').includes('text/html');
}

// 교육부 최신 감사결과 JSON — 자동 수집으로 하루 두 번 바뀌는 파일이므로
// 절대 캐시-우선으로 두지 않는다. 항상 네트워크를 먼저 확인하고, 실패(오프라인) 때만 캐시본을 돌려준다.
// (앱은 실패 시 localStorage 의 last-good 을 따로 쓰고, 신선도 배지로 지연을 표시한다)
function isMoeNoticesRequest(request) {
  try {
    const path = new URL(request.url).pathname;
    return path === '/moe-audit-notices.json' || path.endsWith('/moe-audit-notices.json');
  } catch (err) {
    return false;
  }
}

// 현행 법령 조문 정적 캐시(laws.json) — 주 1회 동기화로 바뀌는 데이터이므로
// 절대 캐시-우선으로 두지 않는다. 항상 네트워크를 먼저 확인하고, 실패(오프라인) 때만 캐시본을 돌려준다.
function isLawsRequest(request) {
  try {
    const path = new URL(request.url).pathname;
    return path === '/laws.json' || path.endsWith('/laws.json');
  } catch (err) {
    return false;
  }
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  if (!req.url.startsWith('http')) return;

  // ── HTML 문서: 네트워크 우선 → 실패 시에만 캐시 (버전 번호를 잊어도 항상 최신 반영)
  if (isHtmlRequest(req)) {
    e.respondWith(
      fetch(req)
        .then(res => {
          const clone = res.clone();
          caches.open(CACHE_NAME).then(c => c.put(req, clone));
          return res;
        })
        .catch(() => caches.match(req).then(c => c || caches.match('./index.html')))
    );
    return;
  }

  // ── 교육부 최신 감사결과 JSON: 무조건 network-first (no-store) → 실패 시 캐시본 폴백
  if (isMoeNoticesRequest(req)) {
    e.respondWith(
      fetch(req, { cache: 'no-store' })
        .then(res => {
          if (res && res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(req, clone));
          }
          return res;
        })
        .catch(() => caches.match(req).then(c => c || Response.error()))
    );
    return;
  }

  // ── 현행 법령 조문 캐시(laws.json): network-first (no-store) → 실패 시 캐시본 폴백
  if (isLawsRequest(req)) {
    e.respondWith(
      fetch(req, { cache: 'no-store' })
        .then(res => {
          if (res && res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(req, clone));
          }
          return res;
        })
        .catch(() => caches.match(req).then(c => c || Response.error()))
    );
    return;
  }

  // ── 그 외 정적 자산(이미지·폰트·JS 등): 캐시 우선, 백그라운드로 최신본 갱신
  e.respondWith(
    caches.match(req).then(cached => {
      const network = fetch(req).then(res => {
        if (res && res.status === 200 && res.type === 'basic') {
          const clone = res.clone();
          caches.open(CACHE_NAME).then(c => c.put(req, clone));
        }
        return res;
      }).catch(() => cached);
      return cached || network;
    })
  );
});
