"""replace_master_barcode_images RPC(0025) 테스트 (rollback-wrapped + 순서 통제 동시 실행).

운영 master 의 모든 바코드 image_url 을 작업 ID 멱등으로 교체하는 RPC 의 불변식을 검증한다: 정상 교체·updated_at
올림·기록, 기대값 불일치 전무, 집합 불일치(추가·누락) 전무, 다른 접두사 URL 거부, 같은 작업 ID already_applied,
0024 와의 순서(추가 먼저 커밋 → 교체 전무 / 교체 먼저 커밋 → 둘 다 성공, 새 바코드만 옛 값),
교체 뒤 옛 updated_at 으로 0022 승인 → content_changed, anon·authenticated 실행 실패.
전용 테스트 DB happycart_test(testdb.connect_test)에서만 실행한다. 운영 happycart 에는 연결하지 않는다.

사용: pipeline/.venv/bin/python test_replace_images.py
"""
from __future__ import annotations

import json
import sys
import threading
import uuid

import psycopg.errors

from test_add_barcode import BRAND, _add, _seed, bc
from test_upload import _ean, _wait_lock_wait
from testdb import connect_test, source_dsn

results = []


def check(name, cond, detail=""):
    results.append((name, cond, detail))


PREFIX = "https://sfnjgzzexshhjlkygnmq.supabase.co/storage/v1/object/public/product-images/products/"
R1, R2, R3 = _ean("990000002510"), _ean("990000002511"), _ean("990000002512")
OLD = "https://ftgsnvvskbadegswvjnp.supabase.co/storage/v1/object/public/product-images/products/old.jpg"


def new_url(b, h="0123456789abcdef"):
    return f"{PREFIX}{b}-{h}.jpg"


def _seed_imgs(cur, barcodes=(R1, R2), img=OLD, **kw):
    mid, exp = _seed(cur, barcodes=barcodes, **kw)
    cur.execute("update product_barcodes set image_url=%s where master_id=%s", (img, mid))
    return mid, exp


def _rep(cur, job, mid, items):
    cur.execute("select public.replace_master_barcode_images(%s, %s, %s::jsonb)", (job, mid, json.dumps(items)))
    return cur.fetchone()[0]


def it(b, exp=OLD, new=None):
    return {"barcode": b, "expected_image_url": exp, "new_image_url": new or new_url(b)}


def _imgs(cur, mid):
    cur.execute("select barcode, image_url from product_barcodes where master_id=%s order by barcode", (mid,))
    return dict(cur.fetchall())


def _updated_at(cur, mid):
    cur.execute("select updated_at from product_masters where id=%s", (mid,))
    return cur.fetchone()[0]


def _log_count(cur, job):
    cur.execute("select count(*) from master_image_replacements where job_id=%s", (job,))
    return cur.fetchone()[0]


def test_applied():
    with connect_test(source_dsn()) as conn, conn.cursor() as cur:
        cur.execute("begin")
        mid, _ = _seed_imgs(cur)
        before = _updated_at(cur, mid)
        job = str(uuid.uuid4())
        r = _rep(cur, job, mid, [it(R2), it(R1)])
        check("정상: applied", r["status"] == "applied", str(r))
        check("정상: 값 바뀜", _imgs(cur, mid) == {R1: new_url(R1), R2: new_url(R2)}, str(_imgs(cur, mid)))
        after = _updated_at(cur, mid)
        check("정상: updated_at 올림", after > before, f"{before} -> {after}")
        check("정상: 돌려준 updated_at = 현재", str(r.get("updated_at")) and
              cur.execute("select %s::timestamptz = %s", (r.get("updated_at"), after)).fetchone()[0], str(r))
        check("정상: 항목 old·new 입력 순서",
              r.get("items") == [{"barcode": R2, "old_image_url": OLD, "new_image_url": new_url(R2)},
                                 {"barcode": R1, "old_image_url": OLD, "new_image_url": new_url(R1)}], str(r))
        cur.execute("select master_id, items from master_image_replacements where job_id=%s", (job,))
        rec = cur.fetchone()
        check("정상: 기록 표", rec is not None and rec[0] == mid and rec[1] == r["items"], str(rec))

        r2 = _rep(cur, job, mid, [it(R1, exp="x"), it(R2, exp="y")])
        check("재실행: already_applied", r2["status"] == "already_applied", str(r2))
        check("재실행: 기록의 새 값", r2.get("items") == r["items"] and r2.get("master_id") == str(mid), str(r2))
        check("재실행: 아무것도 안 바뀜", _updated_at(cur, mid) == after and _log_count(cur, job) == 1)
        conn.rollback()


def test_null_expected():
    """이미지 없는 바코드(image_url null)는 expected null 로 맞춘다."""
    with connect_test(source_dsn()) as conn, conn.cursor() as cur:
        cur.execute("begin")
        mid, _ = _seed_imgs(cur, barcodes=(R1,), img=None)
        r = _rep(cur, str(uuid.uuid4()), mid, [it(R1, exp=None)])
        check("null 기대값: applied", r["status"] == "applied", str(r))
        conn.rollback()


def _assert_nochange(cur, mid, before_imgs, before_at, job, label):
    check(f"{label}: 값 그대로", _imgs(cur, mid) == before_imgs, str(_imgs(cur, mid)))
    check(f"{label}: updated_at 그대로", _updated_at(cur, mid) == before_at)
    check(f"{label}: 기록 없음", _log_count(cur, job) == 0)


def test_mismatches():
    cases = [
        ("기대값 불일치", lambda: [it(R1), it(R2, exp=OLD + "?other")], [{"barcode": R2, "reason": "expected_mismatch"}]),
        ("누락", lambda: [it(R1)], [{"barcode": R2, "reason": "missing_from_items"}]),
        ("추가", lambda: [it(R1), it(R2), it(R3, exp=None)], [{"barcode": R3, "reason": "not_in_master"}]),
        ("다른 접두사", lambda: [it(R1), it(R2, new="https://evil.example/products/x.jpg")],
         [{"barcode": R2, "reason": "invalid_url"}]),
        ("다른 프로젝트 접두사", lambda: [it(R1, new=OLD), it(R2)], [{"barcode": R1, "reason": "invalid_url"}]),
        ("접두사만", lambda: [it(R1, new=PREFIX), it(R2)], [{"barcode": R1, "reason": "invalid_url"}]),
    ]
    for label, items, want in cases:
        with connect_test(source_dsn()) as conn, conn.cursor() as cur:
            cur.execute("begin")
            mid, _ = _seed_imgs(cur)
            if label == "추가":
                other, _ = _seed_imgs(cur, barcodes=(R3,), name="다른", ing="i-other", img=None)
            bi, ba, job = _imgs(cur, mid), _updated_at(cur, mid), str(uuid.uuid4())
            r = _rep(cur, job, mid, items())
            check(f"{label}: mismatch", r["status"] == "mismatch", str(r))
            check(f"{label}: 사유", r.get("mismatches") == want, str(r.get("mismatches")))
            _assert_nochange(cur, mid, bi, ba, job, label)
            conn.rollback()


def test_not_found_and_bad_input():
    with connect_test(source_dsn()) as conn, conn.cursor() as cur:
        cur.execute("begin")
        r = _rep(cur, "j-nf", "00000000-0000-0000-0000-000000000000", [it(R1)])
        check("not_found", r["status"] == "not_found", str(r))
        mid, _ = _seed_imgs(cur)
        for label, job, items in (("빈 작업 ID", "", [it(R1)]), ("빈 항목", "j", []),
                                  ("중복 바코드", "j", [it(R1), it(R1)]),
                                  ("new_image_url 없음", "j", [{"barcode": R1, "expected_image_url": OLD}])):
            cur.execute("savepoint s")
            try:
                _rep(cur, job, mid, items)
                check(f"형식 오류({label}) 22023", False, "통과됨")
            except psycopg.errors.InvalidParameterValue:
                check(f"형식 오류({label}) 22023", True)
            cur.execute("rollback to savepoint s")
        conn.rollback()


def test_approve_after_replace():
    with connect_test(source_dsn()) as conn, conn.cursor() as cur:
        cur.execute("begin")
        mid, _ = _seed_imgs(cur)
        old_at = _updated_at(cur, mid)
        r = _rep(cur, str(uuid.uuid4()), mid, [it(R1), it(R2)])
        cur.execute("select public.approve_service_products(%s::jsonb)", (json.dumps(
            [{"id": str(mid), "updated_at": old_at.isoformat(), "expected_status": "unverified"}]),))
        a = cur.fetchone()[0]
        check("0022: 옛 updated_at 승인 content_changed",
              a["ok"] is False and a["mismatches"] == [{"id": str(mid), "reason": "content_changed"}], str(a))
        cur.execute("select public.approve_service_products(%s::jsonb)", (json.dumps(
            [{"id": str(mid), "updated_at": r["updated_at"], "expected_status": "unverified"}]),))
        a = cur.fetchone()[0]
        check("0022: 새 updated_at 승인 ok", a["ok"] is True, str(a))
        conn.rollback()


def test_privileges():
    with connect_test(source_dsn()) as c, c.cursor() as cur:
        cur.execute("select public.replace_master_barcode_images_version()")
        check("0025 버전 = 25", cur.fetchone()[0] == 25)
        for fn in ("public.replace_master_barcode_images(text, uuid, jsonb)",
                   "public.replace_master_barcode_images_version()"):
            short = fn.split("(")[0].split(".")[1]
            for role, want in (("anon", False), ("authenticated", False), ("datadesk_review", False),
                               ("service_role", True)):
                cur.execute("select has_function_privilege(%s, %s, 'execute')", (role, fn))
                got = cur.fetchone()[0]
                check(f"권한 {short}: {role} execute={want}", got is want, str(got))
            cur.execute("select exists(select 1 from pg_proc p, aclexplode(p.proacl) a "
                        "where p.oid=%s::regprocedure and a.grantee=0)", (fn,))
            check(f"권한 {short}: public 없음", cur.fetchone()[0] is False)
        for role in ("anon", "authenticated"):
            check(f"기록 표: {role} select 불가",
                  cur.execute("select has_table_privilege(%s, 'public.master_image_replacements', 'select')",
                              (role,)).fetchone()[0] is False)
            for call in ("select public.replace_master_barcode_images('j', null, '[]'::jsonb)",
                         "select public.replace_master_barcode_images_version()"):
                cur.execute("savepoint s")
                try:
                    cur.execute(f"set local role {role}")
                    cur.execute(call)
                    check(f"실제 호출 {role} 거부: {call[14:50]}", False, "실행됨")
                except psycopg.errors.InsufficientPrivilege:
                    check(f"실제 호출 {role} 거부: {call[14:50]}", True)
                cur.execute("rollback to savepoint s")
        cur.execute("select prosecdef, proconfig from pg_proc "
                    "where oid='public.replace_master_barcode_images(text, uuid, jsonb)'::regprocedure")
        sd, cfg = cur.fetchone()
        check("security definer·빈 search_path", sd is True and cfg == ['search_path=""'], str(cfg))
        c.rollback()


def _cleanup():
    with connect_test(source_dsn()) as c, c.cursor() as cur:
        cur.execute("delete from master_image_replacements where job_id like 'test-0025-%'")
        cur.execute("delete from product_barcodes where barcode = any(%s)", ([R1, R2, R3],))
        cur.execute("delete from product_masters where brand=%s", (BRAND,))


def _run(conn, key, fn, res, errs):
    try:
        with conn.cursor() as cx:
            res[key] = fn(cx)
        conn.commit()
    except Exception as e:  # noqa
        errs[key] = f"{type(e).__name__}: {str(e)[:80]}"
        conn.rollback()


def test_order_add_first():
    """0024 가 R3 추가를 먼저 하고(커밋 전) 교체가 master 잠금을 기다린다 → 추가 커밋 뒤 교체는 집합 불일치로 전무."""
    res, errs = {}, {}
    try:
        with connect_test(source_dsn()) as c, c.cursor() as cur:
            mid, exp = _seed_imgs(cur)
        job = "test-0025-" + uuid.uuid4().hex
        with connect_test(source_dsn()) as a, connect_test(source_dsn()) as b:
            ra = _add(a.cursor(), mid, exp, [bc(R3)])  # 커밋 전: master 잠금 쥠
            check("추가 먼저: 0024 inserted", ra["barcodes"] == [{"barcode": R3, "status": "inserted"}], str(ra))
            t = threading.Thread(target=_run, args=(b, "R", lambda cx: _rep(cx, job, mid, [it(R1), it(R2)]), res, errs))
            t.start()
            check("추가 먼저: 교체가 잠금 대기", _wait_lock_wait(b.info.backend_pid))
            a.commit()
            t.join(timeout=30)
        r = res.get("R", {})
        check("추가 먼저: 예외 없음", not errs, str(errs))
        check("추가 먼저: 교체 mismatch(R3 누락)", r.get("status") == "mismatch"
              and r.get("mismatches") == [{"barcode": R3, "reason": "missing_from_items"}], str(r))
        with connect_test(source_dsn()) as c, c.cursor() as cur:
            check("추가 먼저: R1·R2 옛 값·R3 추가값", _imgs(cur, mid) == {R1: OLD, R2: OLD, R3: None}, str(_imgs(cur, mid)))
            check("추가 먼저: 기록 없음", _log_count(cur, job) == 0)
    finally:
        _cleanup()


def test_order_replace_first():
    """교체가 먼저(커밋 전 master 잠금 쥠) → 0024 는 기다린다 → 교체 커밋 뒤 0024 도 성공, 새 바코드만 옛 값."""
    res, errs = {}, {}
    try:
        with connect_test(source_dsn()) as c, c.cursor() as cur:
            mid, exp = _seed_imgs(cur)
        job = "test-0025-" + uuid.uuid4().hex
        add_img = OLD + "?r3"
        with connect_test(source_dsn()) as a, connect_test(source_dsn()) as b:
            rr = _rep(b.cursor(), job, mid, [it(R1), it(R2)])
            check("교체 먼저: applied", rr.get("status") == "applied", str(rr))
            t = threading.Thread(target=_run, args=(a, "A", lambda cx: _add(cx, mid, exp, [dict(bc(R3), image_url=add_img)]),
                                                     res, errs))
            t.start()
            check("교체 먼저: 0024 가 master 잠금 대기", _wait_lock_wait(a.info.backend_pid))
            b.commit()
            t.join(timeout=30)
        check("교체 먼저: 예외 없음", not errs, str(errs))
        check("교체 먼저: 0024 inserted", res.get("A", {}).get("barcodes") == [{"barcode": R3, "status": "inserted"}],
              str(res.get("A")))
        with connect_test(source_dsn()) as c, c.cursor() as cur:
            check("교체 먼저: R1·R2 새 값, R3 만 옛(추가) 값",
                  _imgs(cur, mid) == {R1: new_url(R1), R2: new_url(R2), R3: add_img}, str(_imgs(cur, mid)))
            check("교체 먼저: 기록 1건", _log_count(cur, job) == 1)
    finally:
        _cleanup()


def test_same_job_concurrent():
    """같은 작업 ID 가 동시에 오면 한쪽 applied, 다른 쪽(잠금 대기 뒤) already_applied."""
    res, errs = {}, {}
    try:
        with connect_test(source_dsn()) as c, c.cursor() as cur:
            mid, _ = _seed_imgs(cur)
        job = "test-0025-" + uuid.uuid4().hex
        with connect_test(source_dsn()) as a, connect_test(source_dsn()) as b:
            r1 = _rep(a.cursor(), job, mid, [it(R1), it(R2)])
            t = threading.Thread(target=_run, args=(b, "B", lambda cx: _rep(cx, job, mid, [it(R1), it(R2)]), res, errs))
            t.start()
            check("같은 작업 동시: 둘째 잠금 대기", _wait_lock_wait(b.info.backend_pid))
            a.commit()
            t.join(timeout=30)
        check("같은 작업 동시: 첫째 applied", r1.get("status") == "applied", str(r1))
        check("같은 작업 동시: 둘째 already_applied", not errs and res.get("B", {}).get("status") == "already_applied",
              str(res) + str(errs))
    finally:
        _cleanup()


def main():
    for t in [test_applied, test_null_expected, test_mismatches, test_not_found_and_bad_input,
              test_approve_after_replace, test_privileges, test_order_add_first, test_order_replace_first,
              test_same_job_concurrent]:
        try:
            t()
        except Exception as e:  # noqa
            check(t.__name__, False, f"예외: {e}")
    failed = sum(1 for _, ok, _ in results if not ok)
    for name, ok, detail in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))
    print(f"\n{len(results) - failed}/{len(results)} pass")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
