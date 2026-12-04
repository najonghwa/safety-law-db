# -*- coding: utf-8 -*-
"""she_law_mcp.py — 안전법규 DB를 Claude Code의 도구(MCP 서버)로 붙인다. 표준 라이브러리만.

목적은 검색기가 아니라 클로드의 답을 원문으로 검증해 더 정확하게 만드는 것이다. 법규·인허가·물질 질문이 오면
클로드는 먼저 평소 지식으로 답하고(클로드 탐색), gather_evidence 로 근거 조문 묶음을 받아 그 답을
맞음·보충·바로잡음으로 검증한다(법령 DB 확인). 답은 질문한 사람의 Claude Code(= 그 사람의 비용)에서 만들어진다.

쓰는 방식 세 가지.
  혼자 쓰기  : 이 폴더를 Claude Code로 열면 .mcp.json 이 이 파일을 도구로 띄운다(로컬 DB).
  여러 명    : 한 명이 서버로 켠다 — python she_law_mcp.py --http 0.0.0.0:8088
              나머지는 각자 명령 한 줄 — claude mcp add --transport http -s user safe-law http://서버IP:8088/mcp
              각자는 파일·DB가 필요 없고, 답을 쓰는 모델은 각자의 Claude Code(토큰도 각자).
  대시보드 API: 환경변수 SHE_LAW_API=http://서버:8777 이면 대시보드(app.py)의 검색 API를 부른다.

프로토콜: MCP stdio(줄 단위 JSON-RPC 2.0, stdout에는 JSON만) 또는 Streamable HTTP(--http, JSON 응답).
"""
import sys, os, re, json, math, sqlite3, datetime, urllib.request, urllib.parse

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "data", "laws.db")
SYN = os.path.join(BASE, "synonyms.json")
API = os.environ.get("SHE_LAW_API", "").rstrip("/")
PROTOCOL = "2024-11-05"
# 1.2 (2026-12-03) 관련도 순 정렬·법률 몫·수록 범위 안내 — /health 에 보여 서버가 새 코드로 켜졌는지 확인한다
VERSION = "1.3"


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ── 질문 → 검색어 ──────────────────────────────────────────────
_STOP = {"무엇", "무엇이", "무엇인가", "어떤", "어떻게", "어디", "언제", "누가", "왜",
         "필요한가", "필요한지", "필요합니까", "필요해", "필요한", "하나요", "인가요",
         "받으려면", "하려면", "하려는데", "있나요", "있는지", "되나요", "될까요",
         "알려줘", "알려주세요", "궁금합니다", "궁금해", "해야", "하는지", "대해",
         "관련", "경우", "때는", "때에", "그리고", "또는", "우리", "저희", "회사",
         # 부탁·동작 말 — 조문을 가리키지 않는데 드물어서 무게만 크게 받는다('정리해줘'·'만들려면'이 검색 16번을 헛돌렸다)
         "정리", "설명", "만들", "들여", "새로", "알려", "보여", "필요", "법적", "뭐가", "뭘", "무슨", "어느", "얼마",
         "한다", "항목별", "단계별", "체계적", "구체적", "갖춰야", "갖추어야", "지켜야"}
_JOSA = re.compile(r"(에서는|에서도|에서의|으로는|으로도|으로의|에게는|에게도|까지는|까지도|부터는|부터도|"
                   r"에는|에도|에의|로는|로도|와는|과는|이란|란|"
                   r"을|를|이|가|은|는|의|에|에서|으로|로|와|과|도|만|까지|부터|에게|께|씩|"
                   r"이나|나|라도|든지|처럼|보다|마다|조차|밖에)$")
_ENDING = re.compile(r"(하려면|하려는|하려고|으려면|려면|해야|하는지|하는데|하는|한|할|합니다|해도|하고|하면|"
                     r"해줘|해주세요|주세요|줘|"
                     r"되는|된|될|시|시에|중인|중|나요|가요|까요|습니까|입니까|인가요|인지|한지|할지)$")
TIMING_Q = re.compile("경과조치|시행일|언제부터|언제까지|기한|개정 전|개정전|유예|종전|계속 유효|소급|적용례")
FORM_Q = re.compile("서식|신청서|양식|별지|제출서류|첨부서류|작성해야")
# 시점 질문에서 '경과조치'와 함께 찾을 핵심어를 고를 때 빼는 말 — 시점·상태를 나타낼 뿐 조문을 가리키지 않는다
TIMING_WORDS = {"개정", "전", "계속", "유효", "유효한", "종전", "이전", "시행", "언제", "적용", "유예", "소급",
                "받은", "받았던", "기존", "이미", "예전", "지금", "아직", "되나", "되는지", "부터", "언제부터",
                "언제까지", "언제까지야", "기한", "까지", "유효해"}
# 앞뒤를 숫자·하이픈으로만 가른다 — 낱말 경계로 가르면 '7803-62-5는'처럼 조사가 붙은 번호를 못 찾았다(한글도 낱말 글자라서)
CAS_RE = re.compile(r"(?<![\d-])(\d{2,7}-\d{2}-\d)(?![\d-])")

_syn = None


def synonyms():
    global _syn
    if _syn is None:
        try:
            with open(SYN, encoding="utf-8") as f:
                _syn = json.load(f).get("synonyms", {})
        except Exception:
            _syn = {}
    return _syn


# '가'·'이'로 끝나는 명사 — 조사로 잘못 떼면 '허가' → '허'(버려짐), '영업허가' → '영업허'가 된다
_NOUN_END = ("허가", "평가", "추가", "증가", "국가", "단가", "원가", "대가", "전문가", "높이", "길이", "깊이", "넓이", "차이")


def _stem(w):
    """끝말 떼기 — 어미 → 조사 → 어미. 어미를 먼저 떼야 '사용하는'이 '사용'이 된다(조사부터 떼면 '사용하').
    조사는 한 번만 — 두 번 떼면 '인허가와' → '인허가' → '인허'처럼 낱말 끝 글자까지 떨어진다.
    한 글자가 남으면 keywords()가 버린다('쓰려면' → '쓰', '하는' → '')."""
    w = _ENDING.sub("", w)
    if not w.endswith(_NOUN_END):
        w = _JOSA.sub("", w)
    return _ENDING.sub("", w)


def keywords(q):
    # 법 이름('화관법상'·'중대재해처벌법은')은 조문 본문에 거의 안 나와 검색만 헛돈다 — 낱말에서 빼고 named_groups()로 쓴다
    laws = [_norm(w) for w in law_words(q)]
    out = []
    for w in re.split(r"[^\w가-힣]+", q):
        if not w or w in _STOP:
            continue
        if any(_norm(w).startswith(n) for n in laws):
            continue
        base = _stem(w)
        if len(base) < 2 or base in _STOP or base.isdigit():
            continue
        if base not in out:
            out.append(base)
    return out


def _norm(s):
    """대조용 — 띄어쓰기·가운뎃점 차이를 없앤다('유해위험물질' = '유해ㆍ위험물질', '고압가스법' 줄임말 대조)."""
    return re.sub(r"[\sㆍ·‧・]", "", s or "").casefold()


# ── 수록 범위 — DB에 없다 ≠ 법에 없다 ───────────────────────────
# 2026-12-03 시험: DB에 없는 법(악취방지법·화학무기법·원자력안전법 …)을 물어도 다른 법 조문 10건이 근거처럼 나갔고
# 아무 안내가 없었다. 빠진 것을 "법이 없다"로 읽지 않도록 결과마다 범위를 밝히고, 질문에 DB에 없는 법 이름이 나오면 따로 알린다.
# 줄임말 → DB 법령 이름에 들어 있는 말(띄어쓰기·가운뎃점 뺀 꼴). 대조 때 DB에 정말 그 이름이 있는지 다시 보므로,
# 수집 대상에서 법이 빠지면 저절로 '범위 밖'으로 나온다.
LAW_ALIASES = {
    "화관법": "화학물질관리법", "유해화학물질관리법": "화학물질관리법",
    "화평법": "화학물질의등록및평가", "화학물질등록평가법": "화학물질의등록및평가",
    "산안법": "산업안전보건법", "산업안전법": "산업안전보건법",
    "중처법": "중대재해", "중대재해법": "중대재해", "중대재해처벌법": "중대재해",
    "위험물법": "위험물안전관리법", "고압가스법": "고압가스안전관리법",
    "폐기물법": "폐기물관리법", "대기법": "대기환경보전법",
    "물환경법": "물환경보전법", "수질법": "물환경보전법", "수질환경보전법": "물환경보전법",
    "토양법": "토양환경보전법", "통합환경법": "통합관리", "통합관리법": "통합관리", "환경오염시설법": "통합관리",
    "소음진동법": "소음진동관리법", "소음진동규제법": "소음진동관리법", "전기안전법": "전기안전관리법",
    "액법": "액화석유가스", "lpg법": "액화석유가스", "액화석유가스법": "액화석유가스", "도시가스법": "도시가스사업법",
    "연구실법": "연구실안전", "연구실안전법": "연구실안전",
    "소방법": "소방기본법", "화재예방법": "화재의예방", "소방시설법": "소방시설설치",
    "오존층법": "오존층", "오존층보호법": "오존층",
    "잔류성오염물질법": "잔류성오염물질", "잔류성오염물질관리법": "잔류성오염물질",
}
# '…법'으로 끝나도 법 이름이 아닌 말(방법·불법 …)과 '관련법' 같은 가리킴 말
_NOT_LAW = {_norm(w) for w in (
    "방법 불법 적법 위법 편법 합법 탈법 문법 용법 해법 기법 공법 수법 화법 입법 사법 필법 비법 요법 작법 어법 "
    "관련법 해당법 본법 동법 각법 타법 현행법 개정법 특별법 관계법 신법 구법 모법 상위법 하위법 실정법 국내법 외국법 "
    "일반법 개별법 이법 그법 무슨법 어떤법 어느법 다른법 관련법률 해당법률 개정법률 이법률 그법률 "
    "측정법 분석법 시험법 계산법 검사법 산정법 처리법 해석법 제조법 사용법 작성법 보관법 저장법 폐기법 운반법 취급법 "
    "세척법 중화법 희석법 소화법 대처법 대응법 예방법 평가법 관리법 확인법 판정법 적용법 구분법 조치법 설치법").split()}
_LAWWORD = re.compile(r"(?<![0-9A-Za-z가-힣ㆍ·])([0-9A-Za-z가-힣ㆍ·]{1,40}?(?:법률|법))"
                      r"(?=$|[^0-9A-Za-z가-힣]|상|에|의|은|는|이|가|을|를|과|와|으로|로|도|만|처럼|보다|까지|부터|대로|하고|이나)")
OUT_EXAMPLES = ("악취방지법", "하수도법", "화학무기법", "원자력안전법", "건축법")
_cache = {"mtime": None}


def _fresh():
    """DB 파일이 바뀌면(update.sh 로 새 DB) 캐시를 비운다."""
    try:
        m = os.path.getmtime(DB)
    except OSError:
        m = None
    if _cache.get("mtime") != m:
        _cache.clear()
        _cache.update(mtime=m, df={})
    return _cache


def _db_law_names():
    """DB에 있는 법 이름(정식·시행령/규칙 뗀 이름·법령군 이름)의 대조용 꼴. 못 읽으면 None."""
    c = _fresh()
    if "names" not in c:
        try:
            if API:
                rows = [(l["name"], g.get("group", "")) for g in _get_json("/api/laws") for l in g.get("laws", [])]
            else:
                con = db()
                rows = con.execute("SELECT name, grp FROM laws WHERE kind!='kosha'").fetchall()
                con.close()
        except Exception:
            return None
        names = set()
        for name, grp in rows:
            names.add(_norm(name))
            names.add(_norm(re.sub(r"\s*(시행령|시행규칙)$", "", name)))
            for g in re.split(r"[()]", grp or ""):
                if g.strip():
                    names.add(_norm(g))
        c["names"] = names
    return c["names"]


def in_db_law(word):
    names = _db_law_names()
    if names is None:
        return True                       # 대조를 못 하면 '범위 밖'이라고 말하지 않는다
    n = _norm(word)
    if n in names:
        return True
    tgt = LAW_ALIASES.get(n)
    return bool(tgt) and any(tgt in x for x in names)


def law_words(question):
    """질문에 나온 법 이름(…법·…법률, 예: '화관법상' → 화관법). DB에 있든 없든.
    띄어 쓴 정식 이름은 앞 낱말까지 붙여 본다 — '고압가스 안전관리법상'을 '안전관리법'으로만 읽어
    'DB에 없는 법'이라고 잘못 경고했었다(2026-12-04)."""
    q = question or ""
    names = None
    out = []
    for m in _LAWWORD.finditer(q):
        w = m.group(1)
        n = _norm(w)
        if len(n) < 2 or n in _NOT_LAW or n.endswith("방법"):
            continue
        if m.start(1) > 0 and q[m.start(1) - 1] == " ":
            if names is None:
                names = _db_law_names() or set()
            before = q[:m.start(1)].split()[-5:]
            for k in range(len(before), 0, -1):
                cand = " ".join(before[-k:] + [w])
                if _norm(cand) in names:
                    w = cand
                    break
        if w not in out:
            out.append(w)
    return out


def laws_not_in_db(question):
    """질문에 나온 법 이름 중 이 DB에 없는 것(예: '화학무기법상' → 화학무기법)."""
    return [w for w in law_words(question) if not in_db_law(w)]


def _law_groups():
    """법령 이름 → 법령군(grp). 법령군 = 그 법의 법률·시행령·시행규칙과 딸린 고시(화관법군에는 규정수량·영업허가 고시도 든다)."""
    c = _fresh()
    if "grp_of" not in c:
        try:
            if API:
                rows = [(l["name"], g.get("group", "")) for g in _get_json("/api/laws") for l in g.get("laws", [])]
            else:
                con = db()
                rows = con.execute("SELECT name, grp FROM laws WHERE kind!='kosha'").fetchall()
                con.close()
        except Exception:
            rows = []
        c["grp_of"] = {name: grp for name, grp in rows if grp}
    return c["grp_of"]


def named_groups(question):
    """질문이 이름으로 가리킨, DB에 있는 법의 법령군. '화관법상 어떤 인허가' → {'화학물질관리법'}.

    2026-12-04 시험: '불화수소 1톤 시설을 새로 만들려면 화관법상 어떤 인허가와 기준이 필요한지' 에 받은 10건에
    화관법 조문이 한 건도 없었다(불화수소가 든 대기환경보전법·노출기준 별표가 차지) — 법 이름은 본문에 안 나와 검색에 안 걸린다."""
    grp_of = _law_groups()
    if not grp_of:
        return set()
    keys = {}
    for name, grp in grp_of.items():
        keys[_norm(name)] = grp
        keys[_norm(re.sub(r"\s*(시행령|시행규칙)$", "", name))] = grp
        for g in re.split(r"[()]", grp):
            if g.strip():
                keys[_norm(g)] = grp
    out = set()
    for w in law_words(question):
        n = _norm(w)
        if n in keys:
            out.add(keys[n])
            continue
        tgt = LAW_ALIASES.get(n)
        if tgt:
            out |= {g for k, g in keys.items() if tgt in k}
    nq = _norm(question)
    out |= {g for k, g in keys.items() if len(k) >= 6 and k in nq}   # 띄어 쓴 정식 이름('화학물질의 등록 및 평가 등에 관한 법률')
    return out


def scope_note():
    """결과 끝에 붙이는 수록 범위 — 숫자는 DB에서 센다."""
    c = _fresh()
    if "scope" not in c:
        try:
            con = db()
            n_grp = con.execute("SELECT count(DISTINCT grp) FROM laws WHERE kind IN ('law','future')").fetchone()[0]
            n_law = con.execute("SELECT count(*) FROM laws WHERE kind='law'").fetchone()[0]
            n_adm = con.execute("SELECT count(*) FROM laws WHERE kind='admrul'").fetchone()[0]
            con.close()
            have = f"{n_grp}개 법의 법률·시행령·시행규칙 {n_law}건과 고시 {n_adm}건, 물질 목록, KOSHA 지침"
        except Exception:
            have = "일부 안전·환경 법령과 고시, 물질 목록, KOSHA 지침"
        others = "·".join(w for w in OUT_EXAMPLES if not in_db_law(w))
        c["scope"] = (
            f"DB에 없다 ≠ 법에 없다 — 이 DB는 {have}만 담는다. 다른 법({others} 등), 고시 대부분, "
            "소방 화재안전기술기준·가스 KGS 코드·전기설비규정·공정시험기준 같은 세부 기술기준, 시행 전 개정, 조례·해석례·판례는 없다. "
            "받은 조문에서 근거를 못 찾은 것은 '확인 안 됨'으로만 적고 '규정 없음·의무 없음·대상 아님'으로 결론 내지 말 것. "
            "받은 조문의 적용 대상이 질문과 다르면(예: 위험물 제조소등 기준 ↔ 일반 건축물 기준) '바로잡음'이 아니라 '보충'으로 쓸 것.")
    return c["scope"]


SUBSTANCE_NOTE = (
    "※ 물질 목록은 CAS 번호가 붙은 행만 대조한다 — '납과 그 화합물'·'○○ 염류'처럼 묶음으로 지정된 항목과 혼합물 함량 기준은 "
    "CAS로 잡히지 않는다. 위험물(품명·지정수량)·고압가스(독성·가연성 가스)는 물질 목록이 아니라 성질로 정하고, 화학무기법 "
    "특정화학물질·마약류 원료물질 목록은 이 DB에 없다. 여기 없다고 '대상 아님'으로 단정하지 말 것.")


# ── 데이터 접근: 로컬 DB 또는 중앙 API ─────────────────────────
def _get_json(path, **params):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def db():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def deep_link(r):
    kind, name, jo = r.get("kind", ""), (r.get("law_name") or "").split(" (시행예정")[0], r.get("jo_short") or ""
    if kind == "kosha":
        return ""
    base = "https://www.law.go.kr/" + urllib.parse.quote(("행정규칙/" if kind == "admrul" else "법령/") + name.replace(" ", ""))
    if kind == "admrul" or not jo or jo.startswith(("부칙", "서식", "별지")):
        return base
    return base + "/" + urllib.parse.quote(jo)


def search(q, tier="", limit=30, grps=None):
    """검색어 하나 → 결과 목록(dict). 동의어 변형을 합친다. grps 를 주면 그 법령군 안에서만(로컬 DB일 때)."""
    if grps and API:
        return []
    variants = [q]
    for term, subs in synonyms().items():
        if term in q:
            for s in subs:
                v = q.replace(term, s)
                if v not in variants:
                    variants.append(v)
    seen, out = set(), []
    for v in variants[:6]:
        rows = _get_json("/api/search", q=v, tier=tier).get("results", []) if API else _search_local(v, tier, limit, grps)
        for r in rows:
            if r["article_id"] not in seen:
                seen.add(r["article_id"])
                out.append(r)
    return out[:limit]


def _search_local(q, tier, limit, grps=None):
    con = db()
    terms = [t for t in re.split(r"\s+", q) if t]
    fts_terms = [t for t in terms if len(t) >= 3]
    short = [t for t in terms if 0 < len(t) < 3]
    tier_sql = " AND l.tier=?" if tier else ""
    grps = sorted(grps or [])
    if grps:
        tier_sql += f" AND l.grp IN ({','.join('?' * len(grps))})"
    rows = []
    if fts_terms:
        match = " AND ".join('"' + t.replace('"', "") + '"' for t in fts_terms)
        sql = ("SELECT a.article_id, a.jo_label, a.jo_short, a.title, a.chapter,"
               " l.name law_name, l.tier, l.kind,"
               " snippet(articles_fts, 2, '<<', '>>', ' … ', 26) snip"
               " FROM articles_fts f JOIN articles a ON a.article_id=f.rowid"
               " JOIN laws l ON l.law_id=a.law_id"
               " WHERE articles_fts MATCH ?" + " AND a.content LIKE ?" * len(short) + tier_sql +
               # 부칙·서식은 짧아 bm25를 독식하므로 벌점, KOSHA 지침은 법령 뒤로
               " ORDER BY bm25(articles_fts, 8.0, 4.0, 1.0)"
               " + (CASE WHEN a.jo_short='부칙' THEN 4.0 WHEN a.chapter='서식' THEN 6.0 ELSE 0.0 END)"
               " + (CASE WHEN l.kind='kosha' THEN 2.5 ELSE 0 END) LIMIT ?")
        params = [match] + [f"%{t}%" for t in short] + ([tier] if tier else []) + grps + [limit]
        try:
            rows = [dict(r) for r in con.execute(sql, params).fetchall()]
        except sqlite3.OperationalError:
            rows = []
    if not rows:
        sql = ("SELECT a.article_id, a.jo_label, a.jo_short, a.title, a.chapter,"
               " l.name law_name, l.tier, l.kind, substr(a.content, 1, 160) snip"
               " FROM articles a JOIN laws l ON l.law_id=a.law_id"
               " WHERE a.content LIKE ?" + tier_sql + " LIMIT ?")
        rows = [dict(r) for r in con.execute(sql, [f"%{q}%"] + ([tier] if tier else []) + grps + [limit]).fetchall()]
    con.close()
    return rows


def article(aid):
    if API:
        return _get_json(f"/api/article/{int(aid)}")
    con = db()
    r = con.execute("SELECT a.*, l.name law_name, l.tier, l.kind, l.source_url"
                    " FROM articles a JOIN laws l ON l.law_id=a.law_id WHERE a.article_id=?", (int(aid),)).fetchone()
    con.close()
    return dict(r) if r else None


def _dedup(rows):
    seen, out = set(), []
    for r in rows:
        k = (r.get("law_name"), r.get("annex"), r.get("cas"))
        if k not in seen:
            seen.add(k)
            out.append(dict(r))
    return out


def _sub_query(q):
    """이름 또는 CAS 하나로 조회. 이름은 띄어쓰기를 무시한다(별표 표기 '디메틸 아민')."""
    if API:
        # 대시보드의 물질 조회는 별표 본문까지 넓게 맞추므로(다른 물질 행이 섞인다) 이름·CAS 일치만 남긴다
        rows = _get_json("/api/substance", q=q).get("matches", [])
        nq = q.replace(" ", "")
        tight = [r for r in rows if r.get("cas") == q or nq in (r.get("name") or "").replace(" ", "")]
        return _dedup(tight if tight else rows[:5])
    con = db()
    if CAS_RE.fullmatch(q):
        rows = con.execute("SELECT cas,name,law_name,annex,context FROM substances WHERE cas=?", (q,)).fetchall()
    else:
        nq = q.replace(" ", "")
        if re.search("[가-힣]", nq):
            rows = con.execute("SELECT cas,name,law_name,annex,context FROM substances"
                               " WHERE replace(name,' ','')=? OR replace(name,' ','') LIKE ? LIMIT 40",
                               (nq, f"%{nq}%")).fetchall()
        else:
            # 영문 약어(DMA 등)는 부분일치하면 다른 물질(DMAB)이 걸린다 — 정확히 같은 이름만.
            # 약어 풀이는 클로드가 하고, 확정은 CAS로 다시 조회한다.
            rows = con.execute("SELECT cas,name,law_name,annex,context FROM substances"
                               " WHERE replace(name,' ','')=? LIMIT 40", (nq,)).fetchall()
    con.close()
    return _dedup([dict(r) for r in rows])


def substance_rows(q):
    """물질 등재 현황. 이름으로 물었어도 이름이 정확히 맞는 행의 CAS로 다시 조회해 전체를 모은다 —
    같은 물질이 별표마다 다른 표기('디메틸아민'/'디메틸 아민')로 들어 있어 CAS가 확정 키다."""
    q = q.strip()
    rows = _sub_query(q)
    if not CAS_RE.fullmatch(q):
        nq = q.replace(" ", "")
        cas = next((r["cas"] for r in rows if r.get("cas") and (r.get("name") or "").replace(" ", "") == nq), None)
        if cas:
            rows = _dedup(_sub_query(cas) + rows)
    return rows


def laws_overview(name=""):
    if API:
        groups = _get_json("/api/laws")
        if not name:
            return groups
        for g in groups:
            for l in g["laws"]:
                if name in l["name"]:
                    return _get_json(f"/api/law/{l['law_id']}/articles")
        return {"error": f"'{name}' 에 맞는 법령 없음"}
    con = db()
    if name:
        law = con.execute("SELECT law_id, name, enforce FROM laws WHERE name LIKE ? ORDER BY law_id LIMIT 1",
                          (f"%{name}%",)).fetchone()
        if not law:
            con.close()
            return {"error": f"'{name}' 에 맞는 법령 없음"}
        arts = con.execute("SELECT article_id, jo_label, chapter FROM articles WHERE law_id=?"
                           " AND chapter NOT IN ('별표','서식') AND jo_short!='부칙' ORDER BY jo_no, jo_branch",
                           (law["law_id"],)).fetchall()
        con.close()
        return {"law": dict(law), "articles": [dict(a) for a in arts]}
    rows = con.execute("SELECT grp, name, tier, enforce FROM laws WHERE kind!='kosha' ORDER BY law_id").fetchall()
    con.close()
    out = {}
    for r in rows:
        out.setdefault(r["grp"], []).append(f"{r['name']} ({r['tier']}, 시행 {r['enforce'] or '-'})")
    return out


def db_date():
    try:
        if API:
            stamp = _get_json("/api/stats").get("bundle_created_at", "")[:10]
        else:
            con = db()
            stamp = con.execute("SELECT value FROM meta WHERE key='bundle_created_at'").fetchone()[0][:10]
            con.close()
        days = (datetime.date.today() - datetime.date.fromisoformat(stamp)).days
        warn = (f" ⚠ {days}일 지난 DB — 그 사이 개정분은 미반영. 답변에 이 사실을 밝힐 것." if days > 90 else "")
        return stamp, warn
    except Exception:
        return "?", ""


# ── 근거 묶음 만들기 (핵심 도구) ────────────────────────────────
def _promulgated_year(label):
    """'부칙 제5조(…) <환경부령 제1184호, 2025. 8. 7.>' → 2025 (없으면 None)."""
    ys = re.findall(r"(\d{4})\.\s*\d{1,2}\.\s*\d{1,2}\.", label)
    return int(ys[-1]) if ys else None


def rank(r, q):
    tier, label, name = r.get("tier", ""), r.get("jo_label", ""), r.get("law_name", "")
    if tier == "KOSHA" or r.get("kind") == "kosha":
        return 3
    if label.startswith(("서식", "별지")):
        # 양식을 물으면 본문 조문보다 앞에(안 그러면 법률 조문이 열 칸을 다 채운다), 아니면 맨 뒤 쪽
        return -0.2 if FORM_Q.search(q) else 2.5
    if label.startswith("별표"):
        return 2
    if label.startswith("부칙"):
        # 다른 법을 고치는 부칙('다른 법령의 개정')은 그 법의 경과조치가 아니라 거의 늘 잡음이다
        if "다른 법령의 개정" in label or "다른 법률의 개정" in label:
            return 4
        # 시점 질문("개정 전 허가는", "언제부터")의 직접 근거는 부칙이라 본문보다 앞에, 아니면 본문 뒤에.
        # 같은 부칙이라도 법률 > 시행령·규칙 > 고시 — 고시는 해마다 비슷한 경과조치가 되풀이된다.
        base = (-0.5 if TIMING_Q.search(q) else 1.5) + {"법률": 0, "시행령": 0.1, "시행규칙": 0.1}.get(tier, 0.2)
        # 오래된 부칙은 조금씩 뒤로(1년에 0.03, 최대 0.6) — 같은 법령 안에서 지금 살아 있는 경과조치가 먼저 뽑히게.
        # 질문에 연도가 있으면 그 해 부칙을 앞으로.
        y = _promulgated_year(label)
        if y:
            base += min(0.6, max(0, datetime.date.today().year - y) * 0.03)
            if str(y) in re.findall(r"(20\d{2})년", q):
                base -= 0.3
    else:
        base = 0 if tier == "법률" else 1
    return base + (0.25 if "(시행예정" in name else 0)


def _df(term):
    """낱말이 든 조문 수(로컬 DB). 드문 낱말일수록 질문의 핵심이라 무겁게 친다."""
    c = _fresh()
    if term in c["df"]:
        return c["df"][term]
    con = db()
    try:
        if "ndoc" not in c:
            c["ndoc"] = con.execute("SELECT count(*) FROM articles").fetchone()[0]
        if len(term) >= 3:
            n = con.execute("SELECT count(*) FROM articles_fts WHERE articles_fts MATCH ?",
                            ('"' + term.replace('"', "") + '"',)).fetchone()[0]
        else:
            n = con.execute("SELECT count(*) FROM articles WHERE content LIKE ?", (f"%{term}%",)).fetchone()[0]
    except sqlite3.OperationalError:
        n = 0
    finally:
        con.close()
    if len(c["df"]) > 5000:
        c["df"].clear()
    c["df"][term] = n
    return n


def _contents(ids):
    if API or not ids:
        return {}
    con = db()
    rows = con.execute(f"SELECT article_id, content FROM articles WHERE article_id IN ({','.join('?' * len(ids))})",
                       list(ids)).fetchall()
    con.close()
    return {r[0]: r[1] for r in rows}


QTY_RE = re.compile(r"^\d")   # '1톤'·'500kg'·'50명'·'2025년' — 질문 속 양·연도
# 제재 조항(벌칙·과태료·허가 취소·준수명령 …)은 다른 조의 의무를 줄줄이 다시 적어 질문 낱말을 거의 다 담는다 →
# 의무의 근거인 조문(허가는 제6조)을 밀어냈다(2026-12-04 'TMA 보관 허가·안전관리자' → 제12조 허가 취소가 위로).
# 질문이 제재를 묻지 않으면 절반만 친다.
SANCTION_HEAD = re.compile(r"벌칙|과태료|양벌|과징금|취소|정지|준수명령|청문|권한의 위임|수수료")
SANCTION_Q = re.compile(r"벌칙|과태료|처벌|벌금|징역|과징금|취소|정지|위반|명령|청문|수수료|위임")


def relevance(question, kws, rows, named=None, sub_terms=()):
    """후보마다 질문 낱말을 얼마나 담았나 — 드문 낱말일수록 무겁고(log N/df), 제목·조 이름에 있으면 한 번 더 센다.

    예전엔 '법률 → 시행령 → 별표' 순서(rank)로 먼저 줄 세워서, '기준'처럼 흔한 낱말 하나로 잡힌 법률 조문이
    질문과 딱 맞는 별표를 밀어냈다(2026-12-03 시험: '제4류 위험물 지정수량'의 시행령 별표1이 41개 중 31위,
    별표·고시에 답이 있는 기술기준 질문 15개 중 11개가 빗나감 → DB에 있는데도 클로드는 '없다'로 읽게 된다).

    2026-12-04: 양('1톤')은 드물어서 가장 무겁게 쳐져 '1톤'이 든 정의 조문·KOSHA 지침을 끌어올렸다 → 흔한 낱말 하나 무게까지.
    물질 이름(sub_terms)은 그 물질이 든 표만 끌어올리는데, 어느 목록에 들었는지는 '물질 등재 현황'이 이미 보여 준다 →
    0.3배로 낮춰 영업허가·취급시설 같은 의무 조문이 밀리지 않게."""
    syn = synonyms()
    terms = list(kws) + (["경과조치"] if TIMING_Q.search(question) else [])
    groups = []
    top_w = 1.0
    for k in dict.fromkeys(terms):
        alts = [k] + [s for s in syn.get(k, []) if s != k]
        if API:
            groups.append(([_norm(a) for a in alts], 1.0))
            continue
        top = max(_df(a) for a in alts)
        # 검색 색인에 0건이어도 버리지 않는다 — '유해위험물질'은 원문 '유해ㆍ위험물질'(가운뎃점)이라 색인엔 없지만
        # 띄어쓰기·가운뎃점을 뺀 대조로는 맞는다(가장 드문 낱말 무게). 활용형('버리려면')은 어차피 아무 데도 안 맞는다.
        w = max(math.log((_fresh().get("ndoc", 20000) + 1) / (top + 1)), 0.1)
        top_w = max(top_w, w)
        if QTY_RE.match(k):
            w = min(w, 1.0)
        elif k in sub_terms:
            w *= 0.3
        groups.append(([_norm(a) for a in alts], w))
    texts = _contents([r["article_id"] for r in rows])
    # 질문이 이름으로 가리킨 법의 조문은 가장 드문 낱말 하나만큼 더 친다 — '화관법상 인허가'에 불화수소가 든 다른 법 별표보다 앞에
    bonus = top_w if named else 0
    grp_of = _law_groups() if named else {}
    sanction_ok = bool(SANCTION_Q.search(question))
    rel = {}
    for r in rows:
        body = _norm(texts.get(r["article_id"]) or r.get("snip") or "")
        head = _norm((r.get("jo_label") or "") + " " + (r.get("title") or ""))
        s = 0.0
        for alts, w in groups:
            if any(a in body for a in alts):
                s += w
            if any(a in head for a in alts):
                s += w
        if s > 0 and grp_of.get(r.get("law_name", "")) in named:
            s += bonus
        if sanction_ok is False and SANCTION_HEAD.search((r.get("jo_label") or "") + " " + (r.get("title") or "")):
            s *= 0.5
        rel[r["article_id"]] = s
    return rel


RANK_WEIGHT = 0.5   # 법률·시행령·별표·부칙 순서(rank)는 관련도가 비슷할 때만 가른다 — 흔한 낱말 하나(log N/df ≈ 1)만큼


def gather(question, max_articles=10):
    kws = keywords(question)
    syn = synonyms()
    kws_law = [syn[k][0] if k in syn else k for k in kws]
    combos = []
    if kws_law != kws:
        combos += [kws_law[:i] for i in range(len(kws_law), 0, -1)]
    combos += [kws[:i] for i in range(len(kws), 0, -1)] + [[k] for k in kws]
    if TIMING_Q.search(question):   # 부칙은 "경과조치"라는 말로만 잡힌다
        core = [k for k in kws if k not in TIMING_WORDS and not k.endswith("법")
                and not re.fullmatch(r"\d{4}년?", k)][:2]
        if core:
            combos.insert(0, core + ["경과조치"])
    buckets, uniq, tried = [], {}, set()
    # 후보를 40건에서 끊지 않는다 — 끊으면 뒤쪽 낱말 하나짜리 검색('규정량')이 안 돌아 그 낱말로만 잡히는 별표가
    # 후보에 아예 못 든다(공정안전보고서 '유해ㆍ위험물질 규정량' 별표13). 순위는 relevance()가 가리므로 후보가 많아도 된다.
    for c in (combos or [[question]])[:16]:
        key = " ".join(c)
        if key in tried:
            continue
        tried.add(key)
        rows = search(key)
        if rows:
            buckets.append(rows)
            for r in rows:
                uniq.setdefault(r["article_id"], r)
    # 물질 등재 현황 (CAS 또는 물질명) — 조문 순위에서 물질 이름 무게를 낮추려고 먼저 찾는다(relevance 설명)
    subs, sub_terms = [], set(CAS_RE.findall(question))
    for cas in sub_terms:
        subs += substance_rows(cas)
    if not subs:
        for k in kws:
            if len(k) >= 3 and not k.endswith(("법", "허가", "신고", "시설", "기준")):
                rows = substance_rows(k)
                if rows:
                    subs += rows
                    sub_terms.add(k)
                    break
    subs = subs[:12]
    # 질문이 법 이름을 댔으면 그 법령군 안에서 낱말마다 한 번 더 찾는다 — 전체 검색에선 물질 이름이 든 다른 법 별표가
    # 후보를 다 채워, '인허가'(→ 허가·신고·등록)·'시설'로 잡혀야 할 그 법의 영업허가·취급시설 조문이 후보에 못 들었다.
    # 낱말은 다 돈다 — 앞 8개만 돌면 '반도체 공정에 쓸 … 공장 창고에'처럼 상황 낱말이 앞을 채운 질문에서
    # 뒤에 온 '허가'·'안전관리자'가 빠져 그 법의 법률 조문이 후보에 하나도 못 들었다(2026-12-04).
    named = named_groups(question)
    if named:
        for k in kws[:16]:
            rows = search(k, limit=20, grps=named)
            if rows:
                buckets.append(rows)
                for r in rows:
                    uniq.setdefault(r["article_id"], r)
    score = {}
    for b in buckets:                       # RRF — 여러 검색어에 함께 잡힌 조문이 위로
        for i, r in enumerate(b):
            score[r["article_id"]] = score.get(r["article_id"], 0) + 1.0 / (60 + i + 1)
    ordered = sorted((uniq[a] for a in score), key=lambda r: (-score[r["article_id"]]))
    # 관련도(질문 낱말을 얼마나 담았나)가 먼저, 법률·시행령·별표·부칙 순서(rank)는 비슷할 때만 — relevance() 설명 참조.
    rel = relevance(question, kws, ordered, named, sub_terms)

    def last_group(r):
        """맨 뒤로 보낼 것 — '다른 법령의 개정' 부칙(거의 늘 엉뚱한 근거)과 KOSHA 지침(법적 근거가 아님)."""
        lab = r.get("jo_label", "")
        if lab.startswith("부칙") and ("다른 법령의 개정" in lab or "다른 법률의 개정" in lab):
            return 2
        return 1 if (r.get("kind") == "kosha" or r.get("tier") == "KOSHA") else 0

    ordered.sort(key=lambda r: (last_group(r), -(rel.get(r["article_id"], 0) - RANK_WEIGHT * rank(r, question)),
                                -score[r["article_id"]]))
    # 꼭 넣을 것 — 관련도가 1위의 40% 이상인 것 중에서
    #  · 법률 본문 조문 3건: 의무의 근거다. 제목에 질문 낱말이 든 시행규칙 조문들에 밀려 빠지지 않게
    #    (폐기물관리법 제17조·화평법 제10조가 그렇게 빠졌었다).
    #  · 시점 질문이면 부칙 3건(법령마다 2건까지): 시행일·경과조치의 근거다. 글이 긴 서식이 흔한 낱말을 다 담아
    #    점수가 높게 나와 부칙을 밀어냈었다.
    top_rel = max([rel.get(r["article_id"], 0) for r in ordered if last_group(r) == 0] or [0])

    def best(pred, n):
        out, per = [], {}
        for r in ordered:
            if last_group(r) or not pred(r) or not (rel.get(r["article_id"], 0) >= 0.4 * top_rel > 0):
                continue
            if r.get("jo_label", "").startswith("부칙"):
                k = r.get("law_name", "")
                if per.get(k, 0) >= 2:
                    continue
                per[k] = per.get(k, 0) + 1
            out.append(r)
            if len(out) >= n:
                break
        return out

    def law_body(r):
        return r.get("tier") == "법률" and not r.get("jo_label", "").startswith(("부칙", "별표", "서식", "별지"))

    # 법 이름을 댄 질문이면 그 법의 법률 조문으로 — 다른 법 법률 조문이 몫을 차지하지 않게
    must = best(lambda r: law_body(r) and _law_groups().get(r.get("law_name", "")) in named, 3) if named else []
    if not must:
        must = best(law_body, 3)
    if TIMING_Q.search(question):
        must += [r for r in best(lambda r: r.get("jo_label", "").startswith("부칙"), 3) if r not in must]
    pos = {r["article_id"]: i for i, r in enumerate(ordered)}
    ordered = must + [r for r in ordered if r not in must]
    # 부칙은 법령마다 2개까지 — 고시가 개정될 때마다 비슷한 경과조치가 쌓여 있어, 막지 않으면
    # 한 고시의 부칙이 열 칸을 다 채우고 정작 법률 부칙이 밀려난다(실제로 있던 일).
    # 긴 별표는 4천 자씩 조각나 있어 같은 별표가 칸을 다 채울 수 있다 → 같은 별표·서식은 2조각, KOSHA 지침은 2건까지.
    picked, per_law, per_annex, forms, kosha = [], {}, {}, 0, 0
    for r in ordered:
        lab = r.get("jo_label", "")
        if lab.startswith(("서식", "별지")):
            if forms >= 3:              # 양식은 3개까지 — 나머지 칸은 의무의 근거인 본문 조문에
                continue
            forms += 1
        if lab.startswith("부칙"):
            key = r.get("law_name", "")
            if per_law.get(key, 0) >= 2:
                continue
            per_law[key] = per_law.get(key, 0) + 1
        if lab.startswith(("별표", "서식", "별지")):
            key = (r.get("law_name", ""), r.get("jo_short") or lab.split(" (")[0])
            if per_annex.get(key, 0) >= 2:
                continue
            per_annex[key] = per_annex.get(key, 0) + 1
        if r.get("kind") == "kosha" or r.get("tier") == "KOSHA":
            if kosha >= 2:
                continue
            kosha += 1
        picked.append(r)
        if len(picked) >= max_articles:
            break
    ordered = sorted(picked, key=lambda r: pos[r["article_id"]])   # 보여 주는 순서는 관련도 순

    stamp, warn = db_date()
    lines = [f"[안전법규 DB 근거 — 기준일 {stamp}]{warn}",
             "※ 최종 답변 순서: 클로드 탐색(도구 전에 정리한 답 그대로) → 법령 DB 확인(맞음·보충·바로잡음·확인 안 됨) → 정리. "
             "자세한 방법은 맨 아래.", ""]
    outside = laws_not_in_db(question)
    if outside:
        names = "·".join(f"「{w}」" for w in outside)
        lines.append(f"■ 수록 범위 밖 — 질문에 나온 {names}은(는) 이 DB에 없는 법입니다. 아래 조문은 다른 법에서 비슷한 낱말로 "
                     "잡힌 것이라 그 법의 근거가 아닙니다. 그 법에 관한 부분은 '클로드 탐색'으로만 답하고 '확인 안 됨'·'바로잡음'의 "
                     "근거로 쓰지 마십시오. DB에 없다는 이유로 '규정 없음·의무 없음'이라고 쓰지 마십시오.")
        lines.append("")
    if subs:
        lines.append("■ 물질 규제 등재 현황 (별표·지정목록 대조 — 등재된 것은 확정, CAS로 확인할 것)")
        for s in subs:
            lines.append(f"  - {s.get('law_name','')} | {s.get('annex','')} | CAS {s.get('cas','')} | {str(s.get('context',''))[:160]}")
        lines.append("  " + SUBSTANCE_NOTE)
        lines.append("")
    if not ordered:
        lines.append("■ 이 질문에 맞는 조문은 DB에 없습니다(수록 범위 밖일 수 있음 — 법이 없다는 뜻이 아님) — 최종 답변은 "
                     "'클로드 탐색'(도구 전에 정리한 평소 지식 답)만 쓰고 '법령 DB 확인'은 쓰지 마십시오. "
                     "법령 용어를 바꿔 search_law 로 한 번 더 찾아볼 수는 있습니다.")
    for i, r in enumerate(ordered, 1):
        full = article(r["article_id"]) or {}
        body = (full.get("content") or "").strip()
        if len(body) > 2000:
            body = body[:2000] + " …(이하 생략 — 필요하면 get_article)"
        tag = ""
        lab = r.get("jo_label", "")
        if lab.startswith("부칙"):
            tag = " [부칙 — 시행일·경과조치]"
        elif lab.startswith(("서식", "별지")):
            tag = " [서식 — 신청서 양식]"
        if "(시행예정" in r.get("law_name", "") or "[시행" in lab:
            tag += " [⚠ 시행예정 — 현행 아님]"
        if (r.get("kind") == "kosha" or r.get("tier") == "KOSHA") and len(body) < 200:
            tag += " [제목만 — 본문은 KOSHA 누리집에서 확인]"
        link = full.get("deep_link") or r.get("deep_link") or deep_link({**r, **full})
        lines.append(f"■ [{i}] {r.get('law_name','')} {lab} ({r.get('tier','')}){tag}")
        if full.get("chapter") and not lab.startswith("부칙"):
            lines.append(f"  장절: {full['chapter']}")
        if link:
            lines.append(f"  원문: {link}")
        lines.append("  " + body.replace("\n", "\n  "))
        lines.append("")
    lines.append(f"※ 검색 범위: 이번에 받은 조문 {len(ordered)}건 기준 — 질문과 관련된 조문이 DB에 더 있을 수 있다"
                 "(search_law 로 다른 낱말 검색).")
    lines.append("※ " + scope_note())
    lines.append("※ 답변 방법: 질문과 상관없는 조문은 무시할 것(검색이 넓게 잡힌 것). 최종 답변은 이 순서로 쓸 것 — "
                 "① '클로드 탐색': 이 도구를 부르기 전에 정리한 답을 위 조문으로 고치지 말고 그대로 적는다"
                 "(도구 전에 쓴 글은 화면 본문에 안 보일 수 있으니 여기 다시 적는다. 정리해 둔 게 없으면 위 결과를 보기 전 알던 내용 기준). "
                 "② '법령 DB 확인': 첫 줄 '맞음 N · 보충 N · 바로잡음 N · 확인 안 됨 N'(0은 뺌), 항목마다 원문 핵심 문구와 "
                 "[법령명 조](위에 있는 조문에만). 맞음 = ① 중 위 조문 문구로 직접 확인된 것만, 보충 = ①에 없던 기한·수량·예외·경과조치 등, "
                 "바로잡음 = ① 중 원문과 다른 것('위에서 …라고 했으나 원문은 …'), 확인 안 됨 = ①의 조 번호·수치·기한 중 위 조문에서 "
                 "근거를 못 찾은 것(틀렸다는 뜻이 아니라 이번 검색으로 확인 못 했다는 뜻 — 한 줄로). ③ '정리': 바로잡은 것이 있으면 고친 결론 한두 줄. "
                 "부칙은 적용 시점(지난 기한은 지났다고), 서식은 양식 항목에만, 시행예정은 날짜를 밝혀 현행과 구분. "
                 "끝에 DB 기준일과 '법적 판단 전 원문(law.go.kr) 확인 필요'.")
    return "\n".join(lines)


# ── MCP 도구 정의 ──────────────────────────────────────────────
INSTRUCTIONS = (
    "이 서버는 한국 안전·보건·환경 법령 DB(화관법·화평법·산안법·중대재해처벌법·위험물법·고압가스법·"
    "폐기물법·대기·물환경·토양·통합환경·소음진동·연구실안전·소방·전기안전·LPG·도시가스 등 21개 법의 법령 63건과 고시 19건의 "
    "조문·부칙·별표·서식, 물질(CAS) 규제 목록, KOSHA 지침)를 제공한다. 목적은 클로드의 답을 제한하는 것이 아니라 "
    "원문으로 검증해 더 정확하게 만드는 것이다.\n"
    "법규·인허가·신고·보관·폐기·MSDS·물질 규제처럼 안전·환경 법과 조금이라도 관련된 질문이면 이 순서로 답한다. "
    "(1) 도구를 부르기 전에, DB를 보기 전 평소 지식으로 답을 먼저 정리한다. "
    "(2) gather_evidence 를 호출한다(필요하면 search_law·get_article·check_substance 를 더 부른다). "
    "(3) 최종 답변을 이 순서로 쓴다 — ① '클로드 탐색': (1)의 답을 DB 결과로 고치지 말고 그대로 적는다(도구 전에 쓴 글은 "
    "화면 본문에 안 보일 수 있으니 반드시 다시 적는다). ② '법령 DB 확인': 첫 줄 '맞음 N · 보충 N · 바로잡음 N · 확인 안 됨 N'(0은 뺀다), "
    "맞음 = ① 중 원문으로 확인된 것, 보충 = ①에 없고 DB에만 있는 것(기한·수량·예외·부칙 경과조치·별표 수치), "
    "바로잡음 = ① 중 원문과 다른 것('위에서 …라고 했으나 원문은 …'), 확인 안 됨 = ①의 조 번호·수치·기한 중 받은 조문에서 "
    "근거를 못 찾은 것(틀렸다는 뜻이 아님). 맞음은 받은 조문 문구로 직접 확인된 것만 쓴다. 항목마다 원문 핵심 문구와 [법령명 제N조]를 "
    "붙이되, 이 표시는 실제로 받은 조문에만 쓴다. 맞는 조문이 없으면 ②는 쓰지 않는다. "
    "③ '정리': 바로잡은 것이 있으면 고친 결론 한두 줄. "
    "(4) 물질은 check_substance 결과(별표 대조)에 등재된 것은 확정 정보다 — 목록에 없다고 '규제 없음'으로 단정하지 않는다"
    "('○○ 화합물'처럼 묶음 지정·혼합물 함량 기준·다른 법 목록은 CAS로 안 잡힌다). "
    "(5) DB를 쓴 답이면 끝에 DB 기준일과 '법적 판단 전 원문(law.go.kr) 확인 필요'를 적는다. "
    "(6) DB에 없다 ≠ 법에 없다. 이 DB에는 다른 법(악취방지법·하수도법·화학무기법·원자력안전법 등), 고시 대부분, "
    "세부 기술기준(소방 화재안전기술기준·가스 KGS 코드·전기설비규정·공정시험기준), 시행 전 개정, 조례·해석례·판례가 없다. "
    "받은 조문에서 근거를 못 찾은 것은 '확인 안 됨'으로만 쓰고 '규정 없음·의무 없음·대상 아님'으로 결론 내지 않는다. "
    "결과에 '수록 범위 밖'이 붙은 법은 클로드 탐색으로만 답한다. 받은 조문의 적용 대상이 질문과 다르면(예: 위험물 제조소등 기준 ↔ "
    "일반 건축물 기준) '바로잡음'이 아니라 '보충'으로 쓴다. "
    "법과 무관한 질문은 DB 없이 평소처럼 답한다."
)

TOOLS = [
    {"name": "gather_evidence",
     "description": "질문 하나로 관련 조문·부칙·별표·서식 전문과 물질 등재 현황을 한 번에 모아 준다. "
                    "안전·환경 법규 질문이면 부르기 전에 평소 지식으로 답을 먼저 정리해 두고, 결과를 받은 뒤 최종 답변을 "
                    "'클로드 탐색'(정리해 둔 답 그대로) → '법령 DB 확인'(맞음·보충·바로잡음, 원문 문구와 [법령명 제N조]) → "
                    "'정리' 순서로 쓴다.",
     "inputSchema": {"type": "object", "properties": {
         "question": {"type": "string", "description": "사용자 질문 원문(한국어)"},
         "max_articles": {"type": "integer", "description": "가져올 조문 수(기본 10, 최대 20)"}},
         "required": ["question"]}},
    {"name": "search_law",
     "description": "법령 전문 검색(키워드, 공백은 AND). 결과는 조문 요약 목록 — 전문은 get_article.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "법령 용어 위주 검색어, 예: '유해화학물질 영업허가'"},
         "tier": {"type": "string", "description": "법률 / 시행령 / 시행규칙 / 고시 / KOSHA (선택)"},
         "limit": {"type": "integer"}}, "required": ["query"]}},
    {"name": "get_article",
     "description": "조문(또는 별표·서식·부칙) 전문과 원문 링크.",
     "inputSchema": {"type": "object", "properties": {"article_id": {"type": "integer"}}, "required": ["article_id"]}},
    {"name": "check_substance",
     "description": "물질(CAS 번호 또는 이름)의 규제 목록 등재 현황 — 유해화학물질·사고대비·제한·금지, 노출기준, "
                    "관리대상 유해물질 등. CAS 번호로 조회하는 것이 정확하다.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "list_laws",
     "description": "수록 법령 목록(법령군별). 법령명을 주면 그 법령의 조문 목차.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}}},
]


def call_tool(name, args):
    if name == "gather_evidence":
        n = max(1, min(int(args.get("max_articles") or 10), 20))
        return gather(str(args.get("question", "")), n)
    if name == "search_law":
        rows = search(str(args.get("query", "")), str(args.get("tier", "") or ""), int(args.get("limit") or 15))
        stamp, warn = db_date()
        out = [f"검색 {len(rows)}건 (DB 기준일 {stamp}){warn}"]
        for r in rows:
            out.append(f"- article_id {r['article_id']} | {r.get('law_name','')} {r.get('jo_label','')} ({r.get('tier','')})"
                       f"\n    {str(r.get('snip','')).replace(chr(10), ' ')[:200]}")
        out.append("※ " + scope_note())
        return "\n".join(out)
    if name == "get_article":
        a = article(args.get("article_id"))
        if not a:
            return "해당 article_id 없음"
        link = a.get("deep_link") or deep_link(a)
        return (f"{a.get('law_name','')} {a.get('jo_label','')} ({a.get('tier','')})"
                + (f"\n장절: {a['chapter']}" if a.get("chapter") else "") + (f"\n원문: {link}" if link else "")
                + "\n\n" + (a.get("content") or ""))
    if name == "check_substance":
        rows = substance_rows(str(args.get("query", "")))
        if not rows:
            return ("이 이름/번호로 DB 목록에 등재된 행이 없음. 이름으로 찾았다면 CAS 번호로 다시 조회해 볼 것. "
                    "그래도 없으면 앞서 쓴 클로드 탐색 답을 유지할 것.\n" + SUBSTANCE_NOTE)
        return "\n".join([f"- {r.get('law_name','')} | {r.get('annex','')} | CAS {r.get('cas','')} | {r.get('name','')}"
                          f"\n    {str(r.get('context',''))[:220]}" for r in rows[:30]] + [SUBSTANCE_NOTE])
    if name == "list_laws":
        nm = str(args.get("name", "") or "")
        res = laws_overview(nm)
        if isinstance(res, dict) and "error" in res:
            res["error"] += " — 이 DB 수록 범위 밖일 수 있음(법이 없다는 뜻이 아님). 이름 없이 list_laws 를 부르면 수록 목록."
        if not nm and isinstance(res, dict):
            res = {"※ 수록 범위": scope_note(), **res}
        return json.dumps(res, ensure_ascii=False, indent=1)[:20000]
    raise ValueError(f"unknown tool {name}")


# ── JSON-RPC (stdio) 루프 ──────────────────────────────────────
def send(msg):
    sys.stdout.buffer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def handle(req):
    """JSON-RPC 메시지 하나 → 응답(dict). 알림(id 없음)이면 None. stdio·HTTP 둘 다 이걸 쓴다."""
    rid, method, params = req.get("id"), req.get("method", ""), req.get("params") or {}
    try:
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "safe-law", "version": VERSION},
                "instructions": INSTRUCTIONS}}
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
        if method == "tools/call":
            try:
                text = call_tool(params.get("name", ""), params.get("arguments") or {})
                return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}], "isError": False}}
            except Exception as e:
                log("tool error:", repr(e))
                return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"도구 오류: {e}"}], "isError": True}}
        if rid is not None:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    except Exception as e:
        log("fatal:", repr(e))
        if rid is not None:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}}
    return None


def main():
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        resp = handle(req)
        if resp is not None:
            send(resp)


def serve_http(bind):
    """여러 명이 쓰는 서버 모드 — MCP를 HTTP로 연다(Streamable HTTP, JSON 응답).

    서버 PC에서:   python she_law_mcp.py --http 0.0.0.0:8088
    각자 PC에서:   claude mcp add --transport http -s user safe-law http://서버IP:8088/mcp
    각자는 파일도 DB도 필요 없다. 도구 호출(조문 검색)만 이 서버로 오고, 질문을 읽고 답을 쓰는
    모델은 각자의 Claude Code라 토큰도 각자의 계정에서 나간다. 이 서버는 검색만 하고 AI를 부르지 않는다.
    """
    import uuid
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    host, _, port = bind.rpartition(":")
    host, port = host or "0.0.0.0", int(port or 8088)

    class H(BaseHTTPRequestHandler):
        def _send(self, code, body=None, extra=None):
            data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            if body is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def do_POST(self):
            path = self.path.split("?")[0].rstrip("/")
            if not path.endswith("/mcp"):          # 앞에 프록시 경로가 붙어도(…/apps/8088/mcp) 받는다
                return self._send(404, {"error": "endpoint is /mcp"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                msg = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return self._send(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "parse error"}})
            msgs = msg if isinstance(msg, list) else [msg]
            out = [r for r in (handle(m) for m in msgs if isinstance(m, dict)) if r is not None]
            extra = {}
            if any(m.get("method") == "initialize" for m in msgs if isinstance(m, dict)):
                extra["Mcp-Session-Id"] = uuid.uuid4().hex     # 세션은 기록만 하고 검사하지 않는다(읽기 전용)
            if not out:
                return self._send(202, None, extra)            # 알림만 온 경우
            self._send(200, out if isinstance(msg, list) else out[0], extra)

        def do_GET(self):
            path = self.path.split("?")[0].rstrip("/")
            if path in ("",) or path.endswith("/health"):
                stamp, _ = db_date()
                return self._send(200, {"ok": True, "server": "safe-law", "version": VERSION, "db_date": stamp, "mcp": "/mcp"})
            self._send(405, None, {"Allow": "POST"})           # 서버→클라이언트 SSE 스트림은 쓰지 않는다

        def do_DELETE(self):
            self._send(200 if self.path.split("?")[0].rstrip("/").endswith("/mcp") else 404, None)

        def log_message(self, fmt, *a):
            log("[http]", self.address_string(), fmt % a)

    stamp, _ = db_date()
    log(f"safe-law MCP 서버 — http://{host}:{port}/mcp (DB 기준일 {stamp})")
    log(f"각자 PC에서:  claude mcp add --transport http -s user safe-law http://<이 PC의 IP>:{port}/mcp")
    ThreadingHTTPServer((host, port), H).serve_forever()


if __name__ == "__main__":
    if "--selftest" in sys.argv:    # python she_law_mcp.py --selftest "질문"
        q = sys.argv[-1] if len(sys.argv) > 2 else "유해화학물질 영업허가를 받으려면 무엇이 필요한가?"
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(gather(q))
    elif "--http" in sys.argv:      # python she_law_mcp.py --http 0.0.0.0:8088
        i = sys.argv.index("--http")
        serve_http(sys.argv[i + 1] if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("-") else "0.0.0.0:8088")
    else:
        main()
