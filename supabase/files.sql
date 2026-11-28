-- Radio Elmer web app: the ham's Radio Elmer folder, kept in their account (project "radio-elmer").
-- The website runs the desktop app itself, which keeps everything as files (settings, licence, radios,
-- working copies, backups, trips). This table holds those files, one row per file, so the same folder
-- follows the ham to any computer. Safe to run again.

create table if not exists public.files (
  user_id     uuid not null default auth.uid() references auth.users (id) on delete cascade,
  path        text not null check (path ~ '^[^/\\]' and path !~ '(^|/)\.\.(/|$)' and length(path) <= 250),
  data        bytea not null check (octet_length(data) <= 4194304),          -- 4 MB per file (radio images are 4-64 KB)
  sha         text not null check (sha ~ '^[0-9a-f]{64}$'),                 -- SHA-256 of data, to sync only what changed
  updated_at  timestamptz not null default now(),
  primary key (user_id, path)
);

alter table public.files enable row level security;
alter table public.files force row level security;
revoke all on public.files from anon;
grant select, insert, update, delete on public.files to authenticated;

drop policy if exists "own files" on public.files;
create policy "own files" on public.files for all to authenticated
  using (user_id = auth.uid()) with check (user_id = auth.uid());

-- 200 MB per account, so one account can't fill the project. (A busy ham's folder is a few MB.)
create or replace function public.files_quota() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  if (select coalesce(sum(octet_length(f.data)), 0) from public.files f
       where f.user_id = new.user_id and f.path <> new.path) + octet_length(new.data) > 209715200 then
    raise exception 'Your Radio Elmer account is full (200 MB). Download and remove old backups first.';
  end if;
  new.updated_at := now();
  return new;
end $$;
revoke execute on function public.files_quota() from public, anon, authenticated;

drop trigger if exists files_quota on public.files;
create trigger files_quota before insert or update on public.files for each row execute function public.files_quota();
