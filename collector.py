# -*- coding: utf-8 -*-
"""collector.py — 인터넷이 되는 PC에서 실행하는 수집기.

국가법령정보센터(law.go.kr)에서 laws.json에 등록된 법령의 현행 본문 HTML을
내려받아 bundle/ 폴더에 저장한다. 인증키(OC) 불필요 — 공개 웹페이지의
서버 렌더링 본문(lsInfoR.do)을 사용한다.

폐쇄망 반입 절차:
  1) 이 스크립트 실행 → bundle/ 폴더 생성 (manifest.json + laws/*.html)
  2) bundle/ 폴더(또는 zip)를 반입 매체로 폐쇄망 서버에 복사
  3) 폐쇄망에서 importer.py 실행 → data/laws.db 갱신

재실행 시 lsiSeq·시행일이 이전 manifest와 같으면 다운로드를 건너뛴다(변경분만 수집).
전체 강제 재수집: python collector.py --force
"""
import sys, io, os, re, json, time, hashlib, urllib.request, urllib.parse
from html import unescape
from datetime import datetime, timezone, timedelta

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

BASE = os.path.dirname(os.path.abspath(__file__))
BUNDLE = os.path.join(BASE, "bundle")
LAWS_DIR = os.path.join(BUNDLE, "laws")
MANIFEST = os.path.join(BUNDLE, "manifest.json")
KST = timezone(timedelta(hours=9))

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SafetyLawCollector/1.0"


def http_get(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def _name_variants(name):
    out = [name, name.replace(" ", "")]
    for n in list(out):  # 중간점 표기 차이 (·  ↔ ㆍ)
        out += [n.replace("·", "ㆍ"), n.replace("ㆍ", "·")]
    seen = set()
    return [n for n in out if not (n in seen or seen.add(n))]


def _hidden(html, el_id):
    """숨은 입력칸 <input id="…" value="…"> 의 값. 없거나 비면 None."""
    m = re.search(r'<input[^>]*\bid="' + re.escape(el_id) + r'"[^>]*>', html)
    v = re.search(r'\bvalue="([^"]*)"', m.group(0)) if m else None
    return v.group(1) if v and v.group(1) else None


def _title_is(html, name):
    """화면 제목 첫 칸(「화학물질관리법 > 법령 > 본문 | …」)이 찾는 이름과 같은가.
    숨은 입력칸은 어느 화면에나 있을 수 있어서, 엉뚱한 화면의 번호를 받아 오지 않게 확인한다."""
    m = re.search(r"<title>(.*?)</title>", html, re.S)
    if not m:
        return False
    head = unescape(m.group(1)).split(">")[0]

    def norm(s):
        return re.sub(r"\s+", "", s).replace("·", "ㆍ")
    return norm(head) == norm(name)


def resolve_law_all(name):
    """법령명 → (현행 lsiSeq, efYd, [(lsiSeq, efYd), …] 시행예정 판).

    현행은 친화 URL의 iframe src에서 뽑는다. 2026-12 law.go.kr 개편 뒤로는 친화 URL이 iframe
    없이 본문 화면을 바로 주고, 번호는 숨은 입력칸(frm_lsiSeq·frm_efYd)에 있다 — 그때는 화면
    제목이 법령명과 같은지 확인한 뒤 그 값을 쓴다. 시행예정 판은 같은 페이지에 적힌 (lsiSeq, efYd)
    쌍 가운데 시행일이 오늘 이후인 것으로 잡는다. 페이지에 안 적혀 있으면(연혁 목록은 JS로
    따로 불러온다) 여기서는 못 본다 — 개편 뒤 화면에는 현행 번호 하나뿐이라 지금은 늘 못 본다.
    조문 단위 시행예정(현행 본문 안의 class="babl")은 importer가 표시한다.
    """
    today = datetime.now(KST).strftime("%Y%m%d")
    for candidate in _name_variants(name):
        url = "https://www.law.go.kr/" + urllib.parse.quote("법령/" + candidate)
        try:
            html = http_get(url)
        except Exception as e:
            print(f"    ! 접속 실패: {e}")
            continue
        m = re.search(r"lsInfoP\.do\?lsiSeq=(\d+)[^\"']*?efYd=(\d*)", html)
        if m:
            cur_seq, cur_ef = m.group(1), m.group(2)
        else:
            cur_seq, cur_ef = _hidden(html, "frm_lsiSeq"), _hidden(html, "frm_efYd") or ""
            if not (cur_seq and cur_seq.isdigit() and _title_is(html, candidate)):
                continue
        pairs = set(re.findall(r"lsiSeq=(\d+)[^\"'<>]{0,80}?efYd=(\d{8})", html))
        futures = sorted({(s, e) for s, e in pairs if e > today and s != cur_seq},
                         key=lambda x: x[1])
        return cur_seq, cur_ef, futures
    return None, None, []


def resolve_law(name):
    """법령명 → (lsiSeq, efYd) 현행만."""
    cur_seq, cur_ef, _ = resolve_law_all(name)
    return cur_seq, cur_ef


def resolve_admrul(name):
    """행정규칙(고시·예규·훈령)명 → admRulSeq."""
    for candidate in _name_variants(name):
        url = "https://www.law.go.kr/" + urllib.parse.quote("행정규칙/" + candidate)
        try:
            html = http_get(url)
        except Exception as e:
            print(f"    ! 접속 실패: {e}")
            continue
        m = re.search(r"admRul(?:Ls)?InfoP\.do\?[^\"']*?admRulSeq=(\d+)", html)
        if m:
            return m.group(1)
        # 2026-12 개편 뒤: 번호가 숨은 입력칸(admRulSeq)에 있다 — 법령과 같은 확인을 거친다
        seq = _hidden(html, "admRulSeq") or _hidden(html, "frm_admRulSeq")
        if seq and seq.isdigit() and _title_is(html, candidate):
            return seq
    return None


def fetch_body(lsi_seq, ef_yd):
    url = (f"https://www.law.go.kr/LSW/lsInfoR.do?lsiSeq={lsi_seq}"
           f"&efYd={ef_yd}&urlMode=lsInfoR")
    return http_get(url)


def fetch_admrul_body(adm_seq):
    return http_get(f"https://www.law.go.kr/LSW/admRulInfoR.do?admRulSeq={adm_seq}")


def safe_filename(name):
    return re.sub(r"[^\w가-힣]+", "_", name).strip("_") + ".html"


def main():
    force = "--force" in sys.argv
    os.makedirs(LAWS_DIR, exist_ok=True)

    prev = {}
    if os.path.exists(MANIFEST) and not force:
        try:
            with open(MANIFEST, encoding="utf-8") as f:
                prev = {it["name"]: it for it in json.load(f).get("items", [])}
        except Exception:
            prev = {}

    with open(os.path.join(BASE, "laws.json"), encoding="utf-8") as f:
        watchlist = json.load(f)

    items, ok, skipped, failed, kept = [], 0, 0, [], []

    def retry(fn, tries=3, wait=3):
        """law.go.kr은 큰 본문(1MB 이상)에서 가끔 읽기 시간 초과가 난다. 두 번 더 시도한다."""
        for i in range(tries):
            try:
                return fn()
            except Exception:
                if i == tries - 1:
                    raise
                print(f"    … 재시도 {i + 1}/{tries - 1}")
                time.sleep(wait)

    def keep_or_fail(name, p, why):
        """받기 실패. 이전 판 파일이 있으면 그걸 유지한다 — 목록에서 빼면 DB에서 법령이 통째로 사라진다.

        2026-10-25 실행에서 소방기본법 시행령·소방시설법 시행령이 시간 초과로 목록에서 빠져
        manifest가 56건이 됐다. 개정도 없었는데 DB에서 사라질 뻔했다. 유지한 건 마지막에
        모아서 알리고 종료코드 1을 낸다 — 자동화가 멈추고, 다시 실행하면 그것만 재시도된다.
        """
        if p and os.path.exists(os.path.join(LAWS_DIR, safe_filename(name))):
            print(f"    !! {why} — 이전 판 유지(개정분 미반영)")
            items.append(p)
            kept.append(name)
        else:
            print(f"    !! {why} — 누락됨")
            failed.append(name)
    for grp in watchlist["groups"]:
        for law in grp["laws"]:
            name = law["name"]
            print(f"[{grp['group']}] {name}")
            lsi_seq, ef_yd, futures = resolve_law_all(name)
            if not lsi_seq:
                keep_or_fail(name, prev.get(name), "법령을 찾지 못함 (법령명 확인 필요)")
                continue
            # 현행 판 + (있으면) 시행예정 판. 시행예정 판은 이름에 날짜를 붙여 별도 항목으로 담는다 —
            # 검색 결과에서 "아직 시행 전"임이 이름만 봐도 드러나야 한다. 시행일이 지나면 그 판이
            # 현행이 되고 "(시행예정 …)" 항목은 다음 실행에서 자연히 빠진다.
            targets = [(name, lsi_seq, ef_yd, "law")] + [
                (f"{name} (시행예정 {e[:4]}-{e[4:6]}-{e[6:]})", s, e, "future") for s, e in futures]
            for tname, tseq, tef, tkind in targets:
                fname = safe_filename(tname)
                p = prev.get(tname)
                if p and p.get("lsi_seq") == tseq and p.get("ef_yd") == tef \
                        and os.path.exists(os.path.join(LAWS_DIR, fname)):
                    print(f"    = 변경 없음 (lsiSeq {tseq}, 시행 {tef}) — 건너뜀")
                    items.append(p)
                    skipped += 1
                    continue

                try:
                    body = retry(lambda: fetch_body(tseq, tef))
                except Exception as e:
                    keep_or_fail(tname, p, f"본문 다운로드 실패: {e}")
                    continue
                if "lawcon" not in body:
                    print("    ! 본문 형식이 예상과 다름 — 저장은 하되 확인 필요")

                path = os.path.join(LAWS_DIR, fname)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(body)
                sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
                items.append({
                    "name": tname, "group": grp["group"], "tier": law["tier"], "kind": tkind,
                    "ministry": grp["ministry"], "lsi_seq": tseq, "ef_yd": tef,
                    "file": "laws/" + fname, "sha256": sha,
                    "source_url": "https://www.law.go.kr/법령/" + name.replace(" ", ""),
                    "fetched_at": datetime.now(KST).isoformat(timespec="seconds"),
                })
                ok += 1
                tag = " · 시행예정" if tkind == "future" else ""
                print(f"    v 저장 ({len(body)//1024} KB, lsiSeq {tseq}, 시행 {tef}{tag})")
                time.sleep(0.7)  # 서버 예의

    for adm in watchlist.get("admrul", []):
        name = adm["name"]
        print(f"[{adm['group']}·고시] {name}")
        adm_seq = resolve_admrul(name)
        fname = safe_filename(name)
        p = prev.get(name)
        if not adm_seq:
            keep_or_fail(name, p, "행정규칙을 찾지 못함 (명칭 확인 필요)")
            continue
        if p and p.get("lsi_seq") == adm_seq \
                and os.path.exists(os.path.join(LAWS_DIR, fname)):
            print(f"    = 변경 없음 (admRulSeq {adm_seq}) — 건너뜀")
            items.append(p)
            skipped += 1
            continue

        try:
            body = retry(lambda: fetch_admrul_body(adm_seq))
        except Exception as e:
            keep_or_fail(name, p, f"본문 다운로드 실패: {e}")
            continue

        path = os.path.join(LAWS_DIR, fname)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        items.append({
            "name": name, "group": adm["group"], "tier": "고시",
            "kind": "admrul", "ministry": adm["ministry"],
            "lsi_seq": adm_seq, "ef_yd": "",
            "file": "laws/" + fname,
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "source_url": "https://www.law.go.kr/행정규칙/" + name.replace(" ", ""),
            "fetched_at": datetime.now(KST).isoformat(timespec="seconds"),
        })
        ok += 1
        print(f"    v 저장 ({len(body)//1024} KB, admRulSeq {adm_seq})")
        time.sleep(0.7)

    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump({
            "created_at": datetime.now(KST).isoformat(timespec="seconds"),
            "collector_version": "1.0",
            "items": items,
        }, f, ensure_ascii=False, indent=2)

    print(f"\n완료: 신규/갱신 {ok}건, 변경없음 {skipped}건, 실패 {len(failed)}건")
    if kept:
        print(f"이전 판 유지 {len(kept)}건(개정분 미반영일 수 있음):", ", ".join(kept))
    if failed:
        print("실패 목록(DB에서 빠짐):", ", ".join(failed))
    print(f"번들 위치: {BUNDLE}")
    if failed or kept:
        # manifest는 이미 완전한 상태로 써 두었다. 종료코드 1로 자동화(update_db.py)를 멈추고,
        # 다시 실행하면 실패·유지분만 재시도된다.
        sys.exit(1)


if __name__ == "__main__":
    main()
