-- 0025: replace_master_barcode_images — 운영 master 의 모든 바코드 대표 이미지(image_url)를 한 번에 교체
--
-- 데이터데스크 "대표 이미지 교체(경로 C)"가 부른다. 작업 ID 로 멱등이다.
--   - 입력: p_job_id(작업 ID, 빈 문자열 불가), p_master_id(운영 master id),
--     p_items([{barcode, expected_image_url, new_image_url}] — 그 master 의 바코드 전부).
--   - 형식 오류(SQLSTATE 22023): job_id 비어 있음, p_items 가 배열이 아니거나 비어 있음, 항목이 객체가 아님,
--     barcode·new_image_url 이 문자열이 아님, expected_image_url 이 문자열·null 이 아님, 같은 바코드 두 번.
--   - 같은 작업 ID 가 기록 표에 있으면 아무것도 바꾸지 않고 status=already_applied 와 그 기록의 값을 돌려준다.
--   - master 를 먼저 for update 로 잠그고(0021·0024 와 같은 순서 — 0024 는 이 잠금이 풀릴 때까지 기다린다),
--     그 master 의 바코드 행을 바코드 순서로 잠근 뒤 집합을 다시 읽는다(READ COMMITTED 새 스냅샷).
--   - master 없음: status=not_found, 아무것도 안 바꾼다.
--   - 바코드별 어긋남 사유: not_in_master(항목에 있으나 그 master 소속 아님), missing_from_items(그 master
--     소속이나 항목에 없음), expected_mismatch(현재 값이 기대값과 다름), invalid_url(새 URL 이 아래 접두사가
--     아님). 하나라도 있으면 status=mismatch, mismatches=[{barcode, reason}] 를 돌려주고 아무것도 안 바꾼다.
--   - 전부 맞으면 image_url 을 전부 바꾸고 product_masters.updated_at 을 올려(0022 노출 승인의 옛 토큰 무효)
--     기록 표에 남기고 status=applied, updated_at, items=[{barcode, old_image_url, new_image_url}] 를 돌려준다.
--
-- 새 URL 접두사: 0011 처럼 이 프로젝트 공개 URL 을 함수 안 상수로 고정한다(인자로 받지 않는다).
--   https://sfnjgzzexshhjlkygnmq.supabase.co/storage/v1/object/public/product-images/products/
--
-- replace_master_barcode_images_version(): 읽기 전용, 25 를 돌려준다. 데스크가 0025 가 있는지 확인한다.
-- 두 함수와 기록 표 모두 service_role 전용(anon·authenticated 불가).
--
-- create or replace / if not exists 라 다시 적용해도 결과가 같다.

create table if not exists public.master_image_replacements (
  job_id text primary key check (length(job_id) > 0),
  master_id uuid not null,
  items jsonb not null,  -- [{barcode, old_image_url, new_image_url}]
  applied_at timestamptz not null default now()
);

alter table public.master_image_replacements enable row level security;
revoke all on table public.master_image_replacements from public;
revoke all on table public.master_image_replacements from anon;
revoke all on table public.master_image_replacements from authenticated;
grant all on table public.master_image_replacements to service_role;

create or replace function public.replace_master_barcode_images(p_job_id text, p_master_id uuid, p_items jsonb)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  c_prefix constant text := 'https://sfnjgzzexshhjlkygnmq.supabase.co/storage/v1/object/public/product-images/products/';
  v_item jsonb;
  v_ord bigint;
  v_bcs text[] := '{}';
  v_rec public.master_image_replacements;
  v_found uuid;
  v_mismatches jsonb;
  v_items jsonb;
  v_at timestamptz;
begin
  if p_job_id is null or length(p_job_id) = 0 then
    raise exception 'p_job_id must be a non-empty string' using errcode = 'invalid_parameter_value';
  end if;
  if p_items is null or jsonb_typeof(p_items) <> 'array' or jsonb_array_length(p_items) = 0 then
    raise exception 'p_items must be a non-empty array' using errcode = 'invalid_parameter_value';
  end if;
  for v_item, v_ord in select e, o from jsonb_array_elements(p_items) with ordinality as t(e, o) loop
    if jsonb_typeof(v_item) <> 'object'
       or jsonb_typeof(v_item->'barcode') is distinct from 'string'
       or jsonb_typeof(v_item->'new_image_url') is distinct from 'string'
       or coalesce(jsonb_typeof(v_item->'expected_image_url'), 'null') not in ('string', 'null') then
      raise exception 'item %: needs barcode·new_image_url strings and expected_image_url string or null', v_ord
        using errcode = 'invalid_parameter_value';
    end if;
    if (v_item->>'barcode') = any(v_bcs) then
      raise exception 'item %: duplicate barcode %', v_ord, v_item->>'barcode' using errcode = 'invalid_parameter_value';
    end if;
    v_bcs := v_bcs || (v_item->>'barcode');
  end loop;

  select * into v_rec from public.master_image_replacements where job_id = p_job_id;
  if found then
    return jsonb_build_object('status', 'already_applied', 'job_id', v_rec.job_id, 'master_id', v_rec.master_id,
                              'items', v_rec.items, 'applied_at', v_rec.applied_at);
  end if;

  -- master 먼저, 그다음 그 master 의 바코드(0021·0024 와 같은 순서).
  select id into v_found from public.product_masters where id = p_master_id for update;
  if v_found is null then
    return jsonb_build_object('status', 'not_found', 'job_id', p_job_id, 'master_id', p_master_id);
  end if;

  -- 같은 작업 ID 가 동시에 들어와 master 잠금을 기다린 경우: 앞선 쪽 기록을 이 스냅샷에서 다시 본다.
  select * into v_rec from public.master_image_replacements where job_id = p_job_id;
  if found then
    return jsonb_build_object('status', 'already_applied', 'job_id', v_rec.job_id, 'master_id', v_rec.master_id,
                              'items', v_rec.items, 'applied_at', v_rec.applied_at);
  end if;

  perform 1 from public.product_barcodes where master_id = p_master_id order by barcode for update;

  with i as (
    select e->>'barcode' as barcode, e->>'expected_image_url' as exp, e->>'new_image_url' as new, o
    from jsonb_array_elements(p_items) with ordinality as t(e, o)
  ), r as (
    select i.o as ord, i.barcode,
           case
             when b.barcode is null then 'not_in_master'
             when b.image_url is distinct from i.exp then 'expected_mismatch'
             when left(i.new, length(c_prefix)) <> c_prefix or length(i.new) = length(c_prefix) then 'invalid_url'
           end as reason
    from i left join public.product_barcodes b on b.barcode = i.barcode and b.master_id = p_master_id
    union all
    select null, b.barcode, 'missing_from_items'
    from public.product_barcodes b
    where b.master_id = p_master_id and not (b.barcode = any(v_bcs))
  )
  select coalesce(jsonb_agg(jsonb_build_object('barcode', barcode, 'reason', reason)
                            order by ord nulls last, barcode), '[]'::jsonb)
    into v_mismatches
  from r where reason is not null;

  if jsonb_array_length(v_mismatches) > 0 then
    return jsonb_build_object('status', 'mismatch', 'job_id', p_job_id, 'master_id', p_master_id,
                              'mismatches', v_mismatches);
  end if;

  select jsonb_agg(jsonb_build_object('barcode', e->>'barcode', 'old_image_url', e->'expected_image_url',
                                      'new_image_url', e->>'new_image_url') order by o)
    into v_items
  from jsonb_array_elements(p_items) with ordinality as t(e, o);

  update public.product_barcodes b set image_url = e->>'new_image_url'
  from jsonb_array_elements(p_items) e
  where b.barcode = e->>'barcode' and b.master_id = p_master_id;

  update public.product_masters set updated_at = now() where id = p_master_id
  returning updated_at into v_at;

  insert into public.master_image_replacements (job_id, master_id, items) values (p_job_id, p_master_id, v_items);

  return jsonb_build_object('status', 'applied', 'job_id', p_job_id, 'master_id', p_master_id,
                            'updated_at', v_at, 'items', v_items);
end;
$$;

revoke all on function public.replace_master_barcode_images(text, uuid, jsonb) from public;
revoke all on function public.replace_master_barcode_images(text, uuid, jsonb) from anon;
revoke all on function public.replace_master_barcode_images(text, uuid, jsonb) from authenticated;
grant execute on function public.replace_master_barcode_images(text, uuid, jsonb) to service_role;

create or replace function public.replace_master_barcode_images_version()
returns integer
language sql
immutable
set search_path = ''
as $$ select 25 $$;

revoke all on function public.replace_master_barcode_images_version() from public;
revoke all on function public.replace_master_barcode_images_version() from anon;
revoke all on function public.replace_master_barcode_images_version() from authenticated;
grant execute on function public.replace_master_barcode_images_version() to service_role;
