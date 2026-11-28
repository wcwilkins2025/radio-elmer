-- Radio Elmer web app: database schema (Supabase project "radio-elmer").
-- Each signed-in ham sees only their own rows. Safe to run again: it drops and
-- recreates only the policies, triggers and functions; tables are created if missing.
--
-- profiles  one row per account (call signs, home town, experience level)
-- radios    the radios in "My radios" (model, role, which base it follows)
-- images    radio memory images: the working copy (one per radio) and every backup

-- ------------------------------------------------------------------ tables
create table if not exists public.profiles (
  id          uuid primary key references auth.users (id) on delete cascade,
  callsign    text check (callsign is null or callsign ~ '^[A-Z0-9/]{3,12}$'),
  gmrs_call   text check (gmrs_call is null or gmrs_call ~ '^[A-Z0-9]{4,10}$'),
  home        text check (home is null or length(home) <= 120),
  level       smallint not null default 1 check (level between 1 and 4),
  prefs       jsonb not null default '{}'::jsonb check (pg_column_size(prefs) <= 65536),
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);

create table if not exists public.radios (
  id          uuid primary key default gen_random_uuid(),
  user_id     uuid not null default auth.uid() references auth.users (id) on delete cascade,
  label       text not null check (length(label) between 1 and 60),
  vendor      text not null check (length(vendor) <= 60),     -- CHIRP driver vendor, e.g. Baofeng
  model       text not null check (length(model) <= 60),      -- CHIRP driver model, e.g. UV-5R
  role        text not null default 'portable' check (role in ('base', 'portable')),
  service     text not null default 'ham' check (service in ('ham', 'gmrs')),
  follows     uuid references public.radios (id) on delete set null,
  settings    jsonb not null default '{}'::jsonb check (pg_column_size(settings) <= 65536),
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  check (follows is null or follows <> id)
);
create index if not exists radios_user_idx on public.radios (user_id);

create table if not exists public.images (
  id          bigint generated always as identity primary key,
  user_id     uuid not null default auth.uid() references auth.users (id) on delete cascade,
  radio_id    uuid not null references public.radios (id) on delete cascade,
  kind        text not null check (kind in ('working', 'download', 'upload', 'verify', 'opened')),
  data        bytea not null check (octet_length(data) between 1 and 1048576),   -- radio images are 4-64 KB
  size        integer generated always as (octet_length(data)) stored,
  note        text check (note is null or length(note) <= 200),
  created_at  timestamptz not null default now()
);
create index if not exists images_radio_idx on public.images (radio_id, created_at desc);
create unique index if not exists images_one_working on public.images (radio_id) where kind = 'working';

-- ------------------------------------------------------------------ row security
alter table public.profiles enable row level security;
alter table public.radios   enable row level security;
alter table public.images   enable row level security;
alter table public.profiles force row level security;
alter table public.radios   force row level security;
alter table public.images   force row level security;

revoke all on public.profiles, public.radios, public.images from anon;
grant select, insert, update, delete on public.profiles, public.radios, public.images to authenticated;
grant usage, select on sequence public.images_id_seq to authenticated;

drop policy if exists "own profile" on public.profiles;
create policy "own profile" on public.profiles for all to authenticated
  using (id = auth.uid()) with check (id = auth.uid());

drop policy if exists "own radios" on public.radios;
create policy "own radios" on public.radios for all to authenticated
  using (user_id = auth.uid())
  with check (user_id = auth.uid()
    and (follows is null or exists (select 1 from public.radios b where b.id = follows and b.user_id = auth.uid())));

drop policy if exists "own images" on public.images;
create policy "own images" on public.images for all to authenticated
  using (user_id = auth.uid())
  with check (user_id = auth.uid()
    and exists (select 1 from public.radios r where r.id = radio_id and r.user_id = auth.uid()));

-- ------------------------------------------------------------------ triggers
create or replace function public.touch_updated_at() returns trigger
language plpgsql set search_path = '' as $$
begin new.updated_at := now(); return new; end $$;

drop trigger if exists profiles_touch on public.profiles;
create trigger profiles_touch before update on public.profiles for each row execute function public.touch_updated_at();
drop trigger if exists radios_touch on public.radios;
create trigger radios_touch before update on public.radios for each row execute function public.touch_updated_at();

-- A profile row for every new account (call signs are filled in later by the app).
create or replace function public.new_profile() returns trigger
language plpgsql security definer set search_path = '' as $$
begin insert into public.profiles (id) values (new.id) on conflict (id) do nothing; return new; end $$;
revoke execute on function public.new_profile() from public, anon, authenticated;

drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created after insert on auth.users for each row execute function public.new_profile();

-- Backups are never deleted automatically; only the ham can delete one (or their whole account).

-- "Delete my account": removes the signed-in ham's account; their rows go with it (on delete cascade).
create or replace function public.delete_me() returns void
language plpgsql security definer set search_path = '' as $$
begin
  if auth.uid() is null then raise exception 'not signed in'; end if;
  delete from auth.users where id = auth.uid();
end $$;
revoke all on function public.delete_me() from public, anon;
grant execute on function public.delete_me() to authenticated;
