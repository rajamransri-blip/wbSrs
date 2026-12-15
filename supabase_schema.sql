create table if not exists bot_config (
  key text primary key,
  value text not null,
  updated_at timestamp with time zone default now()
);

create table if not exists build_jobs (
  id uuid primary key default gen_random_uuid(),
  app_name text not null,
  status text default 'queued',
  apk_url text,
  created_at timestamp with time zone default now()
);
