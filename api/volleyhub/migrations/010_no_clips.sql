-- Parts of a match video that cannot be used for clips (camera knocked, moved, covered...): the stats stay.
-- [{"from_s": 3150, "to_s": 4400, "note": "set 3: tripod hit by the ball"}]
alter table video add column no_clips jsonb not null default '[]';
