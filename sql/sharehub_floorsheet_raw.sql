-- =====================================================================
-- Arthotix - staging table for the ShareHub floorsheet-history backfill
-- (real, timestamped trades for 2025-12-13 .. 2026-12-09, the gap before
-- your live saved data begins). Filled gradually by a scheduled GitHub
-- Actions workflow (fetch_sharehub_floorsheet_history.py), a few hours at
-- a time, resuming automatically on each scheduled run.
-- Run the WHOLE file ONCE in Supabase -> SQL Editor. Safe to run twice.
-- =====================================================================

create table if not exists public.sharehub_floorsheet_raw (
    symbol             text not null,
    name               text,
    buyer_member_id    text,
    buyer_broker_name  text,
    seller_member_id   text,
    seller_broker_name text,
    contract_id        text not null,
    quantity           numeric,
    rate               numeric,
    amount             numeric,
    business_date      date not null,
    trade_time         timestamptz,
    primary key (symbol, business_date, contract_id)
);
create index if not exists idx_sharehub_floorsheet_raw_day on public.sharehub_floorsheet_raw (business_date);

create table if not exists public.sharehub_floorsheet_days_done (
    business_date date primary key,
    total_items   int not null,
    fetched_at    timestamptz not null default now()
);

alter table public.sharehub_floorsheet_raw enable row level security;
alter table public.sharehub_floorsheet_days_done enable row level security;
drop policy if exists "sharehub floorsheet raw readable" on public.sharehub_floorsheet_raw;
create policy "sharehub floorsheet raw readable" on public.sharehub_floorsheet_raw for select using (true);
drop policy if exists "sharehub floorsheet days done readable" on public.sharehub_floorsheet_days_done;
create policy "sharehub floorsheet days done readable" on public.sharehub_floorsheet_days_done for select using (true);
