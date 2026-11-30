-- Searchable clip catalogue: descriptions and tags, the matches a clip shows, and clips imported as files
-- (made outside the hub, e.g. with the coach's own scripts) next to the ones the worker renders.
alter table clip
    add column description text,
    add column tags        text[] not null default '{}',
    add column source      text not null default 'hub' check (source in ('hub', 'file')),
    add column match_ids   int[] not null default '{}',
    add column staff_only  boolean not null default false;

update clip set match_ids = coalesce((select array_agg(distinct (s ->> 'match_id')::int)
                                      from jsonb_array_elements(spec -> 'segments') s
                                      where s ? 'match_id'), '{}');
create index clip_match_ids on clip using gin (match_ids);
create index clip_tags on clip using gin (tags);
